#include <cstring>
#include <string>
#include "decoder.h"

extern "C" {

void* theengs_init(void) {
    return new TheengsDecoder();
}

void theengs_free_decoder(void* decoder) {
    if (decoder) {
        delete static_cast<TheengsDecoder*>(decoder);
    }
}

const char* theengs_decode(void* decoder, const char* json_input) {
    if (!decoder || !json_input) return nullptr;
    auto* dec = static_cast<TheengsDecoder*>(decoder);
    StaticJsonDocument<2048> doc;
    DeserializationError err = deserializeJson(doc, json_input);
    if (err) return nullptr;

    JsonObject bleObject = doc.as<JsonObject>();
    if (dec->decodeBLEJson(bleObject) >= 0) {
        std::string buf;
        serializeJson(bleObject, buf);
        return strdup(buf.c_str());
    }
    return nullptr;
}

void theengs_free_string(const char* str) {
    if (str) {
        free(const_cast<char*>(str));
    }
}

const char* theengs_get_properties(void* decoder, const char* model_id) {
    if (!decoder || !model_id) return nullptr;
    auto* dec = static_cast<TheengsDecoder*>(decoder);
    std::string props = dec->getTheengProperties(model_id);
    if (props.empty()) return nullptr;
    return strdup(props.c_str());
}

}
