#pragma once
#include <iomanip>
#include <ostream>
#include <sstream>
#include <string>
#include <vector>

namespace capstone {
inline std::string protocolJsonString(const std::string& value) {
    std::ostringstream out;
    out << '"';
    for (unsigned char c : value) {
        switch (c) {
        case '"': out << "\\\""; break;
        case '\\': out << "\\\\"; break;
        case '\b': out << "\\b"; break;
        case '\f': out << "\\f"; break;
        case '\n': out << "\\n"; break;
        case '\r': out << "\\r"; break;
        case '\t': out << "\\t"; break;
        default:
            if (c < 0x20) {
                out << "\\u" << std::hex << std::setw(4) << std::setfill('0')
                    << static_cast<unsigned int>(c) << std::dec << std::setfill(' ');
            } else out << static_cast<char>(c);
        }
    }
    out << '"';
    return out.str();
}
inline void writeProtocolE2Route(
    std::ostream& out, bool& first,
    const std::string& depot, const std::vector<std::string>& customers) {
    if (!first) out << ',';
    first = false;
    out << "{\"dp\":" << protocolJsonString(depot) << ",\"path\":["
        << protocolJsonString(depot);
    for (const auto& customer : customers) out << ',' << protocolJsonString(customer);
    out << ',' << protocolJsonString(depot) << "]}";
}
} // namespace capstone
