#pragma once
#include <boost/multiprecision/cpp_int.hpp>
#include <cctype>
#include <cstdint>
#include <limits>
#include <stdexcept>
#include <string>
#include <vector>

namespace capstone_e1_exact {
using boost::multiprecision::cpp_int;
struct LexicalGrid {
    bool valid = false;
    std::int64_t scale = 0;
    std::int64_t capacity_ticks = 0;
    std::int64_t total_demand_ticks = 0;
    std::string reason;
};

inline cpp_int ten_pow(int exponent) {
    if (exponent < 0 || exponent > 120)
        throw std::invalid_argument("E1_DECIMAL_EXPONENT_OUT_OF_RANGE");
    cpp_int result = 1;
    while (exponent--) result *= 10;
    return result;
}

inline bool decimal_at_scale(const std::string &lexeme, std::int64_t scale,
                             std::int64_t &ticks) {
    if (scale <= 0 || lexeme.empty()) return false;
    std::size_t i = 0;
    if (lexeme[i] == '+') ++i;
    if (i == lexeme.size() || lexeme[i] == '-') return false;
    cpp_int significand = 0;
    bool sawDigit = false, dot = false;
    int fractionDigits = 0;
    while (i < lexeme.size()) {
        const char ch = lexeme[i];
        if (ch >= '0' && ch <= '9') {
            significand *= 10;
            significand += ch - '0';
            sawDigit = true;
            if (dot) ++fractionDigits;
            if (fractionDigits > 120) return false;
            ++i;
        } else if (ch == '.' && !dot) {
            dot = true;
            ++i;
        } else break;
    }
    if (!sawDigit) return false;
    int exponent = 0;
    if (i < lexeme.size() && (lexeme[i] == 'e' || lexeme[i] == 'E')) {
        ++i;
        int sign = 1;
        if (i < lexeme.size() && (lexeme[i] == '-' || lexeme[i] == '+')) {
            if (lexeme[i] == '-') sign = -1;
            ++i;
        }
        if (i == lexeme.size() || !std::isdigit(static_cast<unsigned char>(lexeme[i])))
            return false;
        while (i < lexeme.size() && std::isdigit(static_cast<unsigned char>(lexeme[i]))) {
            if (exponent > 120) return false;
            exponent = exponent * 10 + lexeme[i++] - '0';
        }
        exponent *= sign;
    }
    if (i != lexeme.size() || exponent > 120 || exponent < -120) return false;
    const int power = exponent - fractionDigits;
    if (power > 120 || power < -120) return false;
    cpp_int numerator = significand * scale;
    cpp_int value;
    if (power >= 0) value = numerator * ten_pow(power);
    else {
        const auto divisor = ten_pow(-power);
        if (numerator % divisor != 0) return false;
        value = numerator / divisor;
    }
    if (value < 0 || value > (std::numeric_limits<std::int64_t>::max)()) return false;
    ticks = value.convert_to<std::int64_t>();
    return true;
}

inline LexicalGrid exact_grid_from_json_lexemes(
    const std::string &q1, const std::vector<std::string> &demand,
    const std::vector<std::string> &wpCapacity,
    const std::vector<std::string> &dpCapacity,
    std::int64_t maximumQ1Ticks = 20000) {
    if (demand.empty() || wpCapacity.empty() || dpCapacity.empty())
        return {false,0,0,0,"EMPTY_E1_GRID_INPUT"};
    std::vector<std::string> all;
    all.push_back(q1);
    all.insert(all.end(), demand.begin(), demand.end());
    all.insert(all.end(), wpCapacity.begin(), wpCapacity.end());
    all.insert(all.end(), dpCapacity.begin(), dpCapacity.end());
    for (std::int64_t scale = 1; scale <= 1000000; scale *= 10) {
        std::int64_t q1Ticks = 0;
        if (!decimal_at_scale(q1, scale, q1Ticks) || q1Ticks <= 0 ||
            q1Ticks > maximumQ1Ticks) continue;
        bool valid = true;
        for (const auto &s : all) {
            std::int64_t t = 0;
            if (!decimal_at_scale(s,scale,t)) {valid = false; break;}
        }
        if (!valid) continue;
        std::int64_t total = 0;
        for (const auto &s : demand) {
            std::int64_t t = 0;
            if (!decimal_at_scale(s,scale,t) ||
                t > (std::numeric_limits<std::int32_t>::max)() - total) {
                valid = false; break;
            }
            total += t;
        }
        if (valid && total > 0)
            return {true,scale,q1Ticks,total,""};
    }
    return {false,0,0,0,"NO_SMALL_EXACT_DECIMAL_QUANTITY_GRID"};
}
} // namespace capstone_e1_exact
