#include "ezsp-spi.h"

// -----------------------------------------------------------------------------
// EM3581 Standalone Bootloader Tool for Linksys Velop WHW03
// Speaks Ember Standalone Bootloader over SPI (AN711 & Silicon Labs EBL protocol)
// -----------------------------------------------------------------------------

static uint16_t crc16_ccitt(const uint8_t *data, size_t len)
{
	uint16_t crc = 0;
	for (size_t i = 0; i < len; i++) {
		crc ^= (uint16_t)data[i] << 8;
		for (int j = 0; j < 8; j++) {
			if (crc & 0x8000)
				crc = (crc << 1) ^ 0x1021;
			else
				crc <<= 1;
		}
	}
	return crc;
}

// Low-level SPI transfer for a bootloader frame
// TX: [0xFD] [len] [payload (len bytes)] [0xA7]
// RX: [0xFD] [len] [payload (len bytes)] [0xA7]
static int btl_txn(int spi, struct pins *p, const uint8_t *tx_payload, size_t tx_len,
		   uint8_t *rx_payload, size_t max_rx, size_t *rx_len, int timeout_ms)
{
	const uint8_t idle = SPI_IDLE;
	uint8_t tx_frame[260];
	uint8_t b = SPI_IDLE;
	int waited_ms = 0;

	if (tx_len > 250)
		return -1;

	// Build TX frame
	tx_frame[0] = SPI_CMD_BTL_FRAME; // 0xFD
	tx_frame[1] = (uint8_t)tx_len;
	if (tx_len > 0)
		memcpy(&tx_frame[2], tx_payload, tx_len);
	tx_frame[2 + tx_len] = SPI_FRAME_TERMINATOR; // 0xA7
	size_t full_tx_len = tx_len + 3;

	// Assert CS and nSSEL_INT
	cs_assert(p);

	// Send TX frame
	spi_raw(spi, tx_frame, NULL, full_tx_len, 1);

	// Wait for response header (clock 0xFF idle bytes)
	while (waited_ms < timeout_ms) {
		spi_raw(spi, &idle, &b, 1, 1);
		if (b != SPI_IDLE)
			break;
		usleep(500);
		waited_ms++;
	}

	if (b == SPI_IDLE) {
		cs_release(p);
		spi_raw(spi, &idle, &b, 1, 0);
		usleep(cfg.gap_us);
		return -2; // Timeout
	}

	if (b == SPI_ERR_RESET) { // 0x00: reset notification from NCP
		uint8_t rst_reason = 0, term = 0;
		spi_raw(spi, &idle, &rst_reason, 1, 1);
		spi_raw(spi, &idle, &term, 1, 0);
		cs_release(p);
		usleep(cfg.gap_us);
		fprintf(stderr, "  [info] NCP reported reset: reason 0x%02X (%s)\n",
		        rst_reason, reset_reason(rst_reason));
		return -4; // Reset notification received
	}

	// Bootloader response starts with 0xFD
	if (b != SPI_CMD_BTL_FRAME) {
		cs_release(p);
		spi_raw(spi, &idle, &b, 1, 0);
		usleep(cfg.gap_us);
		return -3; // Unexpected start byte
	}

	// Read length byte
	uint8_t resp_len = 0;
	spi_raw(spi, &idle, &resp_len, 1, 1);

	// Read payload
	size_t to_read = resp_len;
	if (to_read > max_rx)
		to_read = max_rx;

	if (to_read > 0) {
		uint8_t pad[260];
		memset(pad, SPI_IDLE, sizeof(pad));
		spi_raw(spi, pad, rx_payload, to_read, 1);
	}
	*rx_len = to_read;

	// Discard any excess payload beyond max_rx
	if (resp_len > to_read) {
		uint8_t dump[64];
		memset(dump, SPI_IDLE, sizeof(dump));
		spi_raw(spi, dump, NULL, resp_len - to_read, 1);
	}

	// Read terminator 0xA7 and release CS
	uint8_t term = 0;
	spi_raw(spi, &idle, &term, 1, 0);
	cs_release(p);
	usleep(cfg.gap_us);

	if (term != SPI_FRAME_TERMINATOR)
		fprintf(stderr, "  warning: frame did not terminate with 0xA7 (got 0x%02X)\n", term);

	return 0;
}

static int btl_cmd_retry(int spi, struct pins *p, const uint8_t *tx_payload, size_t tx_len,
			 uint8_t *rx_payload, size_t max_rx, size_t *rx_len, int timeout_ms)
{
	int ret = -1;
	for (int i = 0; i < 5; i++) {
		ret = btl_txn(spi, p, tx_payload, tx_len, rx_payload, max_rx, rx_len, timeout_ms);
		if (ret != -4) // Not a reset notification, return actual result
			return ret;
		usleep(cfg.gap_us);
	}
	return ret;
}

// In AN711, polling for status/response is done by sending 'Q' (0x51)
static int btl_poll(int spi, struct pins *p, uint8_t *rx, size_t max_rx, size_t *rx_len, int timeout_ms)
{
	uint8_t q[1] = { 0x51 }; // 'Q'
	return btl_cmd_retry(spi, p, q, 1, rx, max_rx, rx_len, timeout_ms);
}

// Reset EM3581 into Standalone Bootloader
static void reset_to_bootloader(struct pins *p)
{
	printf("==> Resetting EM3581 into Standalone Bootloader (nWAKE low across nRESET)...\n");
	gpio_set(p->wake, 0);
	gpio_set(p->reset, 0);
	msleep(50);
	gpio_set(p->reset, 1);
	msleep(100);
	gpio_set(p->wake, 1);
	msleep(200);
}

// Reset EM3581 back to Application
static void reset_to_application(struct pins *p)
{
	printf("==> Resetting EM3581 into Application mode (nWAKE high across nRESET)...\n");
	gpio_set(p->wake, 1);
	gpio_set(p->reset, 0);
	msleep(50);
	gpio_set(p->reset, 1);
	msleep(300);
}

static int do_query(int spi, struct pins *p)
{
	uint8_t rx[64];
	size_t rx_len = 0;

	printf("--> Querying Bootloader...\n");
	int ret = btl_poll(spi, p, rx, sizeof(rx), &rx_len, 2000);
	if (ret != 0 || rx_len < 1 || rx[0] != 0x1A) {
		fprintf(stderr, "Error: Bootloader query failed (ret=%d, len=%zu, byte0=0x%02X)\n",
		        ret, rx_len, rx_len ? rx[0] : 0);
		return -1;
	}

	// Fetch Query Data frame ('R' = 0x52)
	ret = btl_poll(spi, p, rx, sizeof(rx), &rx_len, 2000);
	if (ret == 0 && rx_len >= 26 && rx[0] == 0x52) {
		uint8_t plat = rx[21];
		uint8_t micro = rx[22];
		uint8_t phy = rx[23];
		uint16_t bl_ver = (uint16_t)rx[24] | ((uint16_t)rx[25] << 8);

		printf("=========================================\n");
		printf("EM3581 Standalone Bootloader Active!\n");
		printf("  Bootloader Version: 0x%04X\n", bl_ver);
		printf("  Platform:           %u\n", plat);
		printf("  Micro:              %u\n", micro);
		printf("  Phy:                %u\n", phy);
		printf("=========================================\n");
	} else {
		printf("=========================================\n");
		printf("EM3581 Standalone Bootloader Active!\n");
		printf("  Status: 0x1A (Query ACK)\n");
		printf("=========================================\n");
	}
	return 0;
}

static int do_flash(int spi, struct pins *p, const char *ebl_path)
{
	FILE *f = fopen(ebl_path, "rb");
	if (!f) {
		perror("open ebl");
		return -1;
	}

	fseek(f, 0, SEEK_END);
	long file_size = ftell(f);
	fseek(f, 0, SEEK_SET);

	if (file_size <= 0) {
		fprintf(stderr, "Invalid EBL file size: %ld\n", file_size);
		fclose(f);
		return -1;
	}

	uint8_t *image_buf = malloc((size_t)file_size);
	if (!image_buf) {
		perror("malloc");
		fclose(f);
		return -1;
	}

	if (fread(image_buf, 1, (size_t)file_size, f) != (size_t)file_size) {
		perror("fread");
		free(image_buf);
		fclose(f);
		return -1;
	}
	fclose(f);

	printf("Loaded %ld bytes from %s\n", file_size, ebl_path);

	// 1. Enter Bootloader
	reset_to_bootloader(p);

	// 2. Query
	if (do_query(spi, p) != 0) {
		fprintf(stderr, "Failed to communicate with bootloader.\n");
		free(image_buf);
		return -1;
	}

	// 3. Directly stream 128-byte XMODEM-CRC blocks over SPI
	size_t offset = 0;
	uint8_t block_num = 1;
	size_t total_blocks = ((size_t)file_size + 127) / 128;
	uint8_t rx[64];
	size_t rx_len = 0;
	int ret = 0;

	printf("==> Flashing %zu blocks (%ld bytes)...\n", total_blocks, file_size);

	while (offset < (size_t)file_size) {
		uint8_t packet[133];
		size_t chunk = (size_t)file_size - offset;
		if (chunk > 128)
			chunk = 128;

		packet[0] = 0x01; // SOH
		packet[1] = block_num;
		packet[2] = (uint8_t)~block_num;
		memcpy(&packet[3], image_buf + offset, chunk);
		if (chunk < 128)
			memset(&packet[3 + chunk], 0xFF, 128 - chunk); // Pad with 0xFF

		uint16_t crc = crc16_ccitt(&packet[3], 128);
		packet[131] = (uint8_t)((crc >> 8) & 0xFF);
		packet[132] = (uint8_t)(crc & 0xFF);

		int acked = 0;
		for (int retry = 0; retry < 5; retry++) {
			ret = btl_cmd_retry(spi, p, packet, 133, rx, sizeof(rx), &rx_len, 3000);
			if (ret == 0 && rx_len > 0 && rx[0] == 0x06) { // ACK
				acked = 1;
				break;
			}
			// If reply didn't come in the same transaction, poll for it
			ret = btl_poll(spi, p, rx, sizeof(rx), &rx_len, 1000);
			if (ret == 0 && rx_len > 0 && rx[0] == 0x06) {
				acked = 1;
				break;
			}
			fprintf(stderr, "\n  [Warning] Retry block %u (rx0=0x%02X)\n",
				block_num, rx_len ? rx[0] : 0);
			usleep(50000);
		}

		if (!acked) {
			fprintf(stderr, "\nFatal: Block %u failed after 5 retries. Aborting.\n", block_num);
			free(image_buf);
			return -1;
		}

		offset += chunk;
		block_num++;

		if ((block_num - 1) % 50 == 0 || offset >= (size_t)file_size) {
			printf("\r  Progress: %zu / %zu blocks (%zu%%)",
			       (size_t)(block_num - 1), total_blocks,
			       (size_t)(offset * 100 / (size_t)file_size));
			fflush(stdout);
		}
	}

	printf("\n--> All data blocks written successfully!\n");

	// 5. Send EOT (0x04)
	uint8_t eot_cmd[1] = { 0x04 }; // EOT
	printf("--> Sending EOT (End of Transmission)...\n");
	ret = btl_cmd_retry(spi, p, eot_cmd, 1, rx, sizeof(rx), &rx_len, 5000);
	if (ret != 0 || rx_len == 0 || rx[0] != 0x06) {
		// Poll for ACK if not in immediate reply
		ret = btl_poll(spi, p, rx, sizeof(rx), &rx_len, 2000);
	}
	if (rx_len > 0 && rx[0] == 0x06) {
		printf("--> EOT ACKed by bootloader!\n");
	} else {
		printf("--> EOT sent (status 0x%02X)\n", rx_len ? rx[0] : 0);
	}

	free(image_buf);

	// 6. Reboot into new firmware
	reset_to_application(p);
	printf("==> EM3581 firmware flash completed!\n");
	return 0;
}

static int verify_whw03_hardware(void)
{
	FILE *f = fopen("/tmp/sysinfo/board_name", "r");
	if (!f)
		f = fopen("/proc/device-tree/model", "r");
	if (!f) {
		fprintf(stderr, "FATAL: Unable to verify board model. This tool is strictly locked to Linksys Velop WHW03 V1.\n");
		return -1;
	}

	char buf[128];
	memset(buf, 0, sizeof(buf));
	if (!fgets(buf, sizeof(buf) - 1, f)) {
		fclose(f);
		return -1;
	}
	fclose(f);

	if (!strstr(buf, "whw03") && !strstr(buf, "WHW03")) {
		fprintf(stderr, "\n============================================================\n");
		fprintf(stderr, "FATAL ERROR: HARDWARE MISMATCH DETECTED!\n");
		fprintf(stderr, "Detected board: %s", buf);
		fprintf(stderr, "This tool is strictly locked to Linksys Velop WHW03 V1.\n");
		fprintf(stderr, "Driving radio GPIOs/SPI on other hardware may cause permanent hardware damage.\n");
		fprintf(stderr, "Aborting execution.\n");
		fprintf(stderr, "============================================================\n\n");
		return -1;
	}
	return 0;
}

int main(int argc, char **argv)
{
	if (argc < 2) {
		fprintf(stderr, "Usage: %s <query | flash <image.ebl>>\n", argv[0]);
		return 1;
	}

	if (verify_whw03_hardware() != 0)
		return 1;

	const char *action = argv[1];
	struct pins p;

	pins_autodetect();
	pins_open(&p);
	int spi = spi_open(cfg.spidev, cfg.speed);

	int rc = 0;
	if (strcmp(action, "query") == 0) {
		reset_to_bootloader(&p);
		rc = do_query(spi, &p);
		reset_to_application(&p);
	} else if (strcmp(action, "flash") == 0) {
		if (argc < 3) {
			fprintf(stderr, "Usage: %s flash <image.ebl>\n", argv[0]);
			rc = 1;
		} else {
			rc = do_flash(spi, &p, argv[2]);
		}
	} else {
		fprintf(stderr, "Unknown command: %s\n", action);
		rc = 1;
	}

	close(spi);
	pins_close(&p);
	return rc;
}
