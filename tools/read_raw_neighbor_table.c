#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <string.h>
#include <unistd.h>
#include <fcntl.h>
#include <sys/ioctl.h>
#include <linux/spi/spidev.h>

#define GPIO_BASE 512

static int fd_spidev, fd_reset, fd_wake, fd_int, fd_ncs, fd_spics;

static int export_gpio(int pin, const char *dir, int val) {
    char buf[64];
    int sys_pin = pin + GPIO_BASE;
    snprintf(buf, sizeof(buf), "/sys/class/gpio/gpio%d/value", sys_pin);
    int fd = open(buf, O_RDWR);
    if (fd < 0) {
        int exp = open("/sys/class/gpio/export", O_WRONLY);
        if (exp >= 0) { snprintf(buf, sizeof(buf), "%d", sys_pin); write(exp, buf, strlen(buf)); close(exp); }
        snprintf(buf, sizeof(buf), "/sys/class/gpio/gpio%d/direction", sys_pin);
        int dir_fd = open(buf, O_WRONLY);
        if (dir_fd >= 0) { write(dir_fd, dir, strlen(dir)); close(dir_fd); }
        snprintf(buf, sizeof(buf), "/sys/class/gpio/gpio%d/value", sys_pin);
        fd = open(buf, O_RDWR);
    }
    if (strcmp(dir, "out") == 0) { char v = val ? '1' : '0'; write(fd, &v, 1); }
    return fd;
}

static void set_gpio(int fd, int v) { char c = v ? '1' : '0'; pwrite(fd, &c, 1, 0); }
static int get_gpio(int fd) { char c; pread(fd, &c, 1, 0); return (c == '1'); }

static uint8_t spi_byte(uint8_t out) {
    uint8_t in = 0;
    struct spi_ioc_transfer tr = { .tx_buf = (uintptr_t)&out, .rx_buf = (uintptr_t)&in, .len = 1, .speed_hz = 1000000, .bits_per_word = 8 };
    ioctl(fd_spidev, SPI_IOC_MESSAGE(1), &tr);
    return in;
}

static int spi_cmd(const uint8_t *tx, size_t tx_len, uint8_t *rx, size_t max_rx, int *rx_len) {
    *rx_len = 0;
    memset(rx, 0, max_rx);
    usleep(1000);
    set_gpio(fd_ncs, 0); set_gpio(fd_spics, 0);
    for (size_t i = 0; i < tx_len; i++) spi_byte(tx[i]);
    int timeout = 500;
    while (get_gpio(fd_int) != 0 && --timeout > 0) usleep(500);
    if (timeout <= 0) { set_gpio(fd_ncs, 1); set_gpio(fd_spics, 1); return -1; }
    int count = 0, start = 0;
    for (int i = 0; i < 256; i++) {
        uint8_t b = spi_byte(0xFF);
        if (!start) { if (b == 0xFF) { usleep(250); continue; } start = 1; }
        if (count < (int)max_rx) rx[count++] = b;
        if (b == 0xA7) break;
    }
    *rx_len = count;
    set_gpio(fd_ncs, 1); set_gpio(fd_spics, 1);
    return 0;
}

int main() {
    fd_reset = export_gpio(49, "out", 1);
    fd_wake  = export_gpio(55, "out", 1);
    fd_int   = export_gpio(50, "in", 0);
    fd_ncs   = export_gpio(56, "out", 1);
    fd_spics = export_gpio(45, "out", 1);
    fd_spidev = open("/dev/spidev1.0", O_RDWR);
    uint8_t mode = SPI_MODE_0, bits = 8; uint32_t speed = 1000000;
    ioctl(fd_spidev, SPI_IOC_WR_MODE, &mode);
    ioctl(fd_spidev, SPI_IOC_WR_BITS_PER_WORD, &bits);
    ioctl(fd_spidev, SPI_IOC_WR_MAX_SPEED_HZ, &speed);

    uint8_t rx[128]; int rx_len = 0;

    // Version v8
    uint8_t ver[] = { 0xFE, 0x05, 0x00, 0x00, 0x01, 0x00, 0x00, 0x08, 0xA7 };
    spi_cmd(ver, sizeof(ver), rx, sizeof(rx), &rx_len);

    printf("=== RAW EM3581 getNeighbor (0x0079) SLOTS ===\n");
    for (int i = 0; i < 8; i++) {
        uint8_t q_neigh[] = { 0xFE, 0x06, (uint8_t)(i + 1), 0x00, 0x01, 0x79, 0x00, (uint8_t)i, 0xA7 };
        spi_cmd(q_neigh, sizeof(q_neigh), rx, sizeof(rx), &rx_len);
        printf("Neighbor[%d] rx_len=%d: ", i, rx_len);
        for (int k = 0; k < rx_len; k++) printf("%02X ", rx[k]);
        printf("\n");
    }

    return 0;
}
