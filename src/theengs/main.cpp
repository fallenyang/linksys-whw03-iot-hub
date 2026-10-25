#include <iostream>
#include <string>
#include "decoder.h"

int main(int argc, char* argv[]) {
    if (argc < 2) {
        std::cerr << "Usage: theengs_decoder '<json_payload>'\n";
        return 1;
    }
    TheengsDecoder decoder;
    StaticJsonDocument<2048> doc;
    DeserializationError err = deserializeJson(doc, argv[1]);
    if (err) {
        std::cerr << "JSON error: " << err.c_str() << "\n";
        return 2;
    }
    JsonObject bleObject = doc.as<JsonObject>();
    if (decoder.decodeBLEJson(bleObject) >= 0) {
        std::string buf;
        serializeJson(bleObject, buf);
        std::cout << buf << std::endl;
        return 0;
    }
    return 3;
}
