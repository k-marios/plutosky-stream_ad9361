#pragma once

#include <chrono>
#include <cstdint>

namespace PlutoSky {

// Tells when a burst that has a time has been late for so long that the program is
// not catching up any more. Asked once at the start of each write, because within a
// write the module catches up by itself.
class TxLateness {
public:
    using Time = std::chrono::steady_clock::time_point;
    static constexpr auto kGiveUp = std::chrono::seconds(1);
    // One in this many packets has to be late before the board's reports count.
    // Single packets are late for other reasons, such as arriving out of order.
    static constexpr uint64_t kFewPackets = 10;

    void reset()
    {
        shortSince_ = Time{};
        reportedSince_ = Time{};
    }

    // shortLead: the write starts with too little lead over the board's clock.
    // reported: the board has just reported late packets. late and sent count the
    // late packets and all packets of the stream.
    bool lasts(const Time now, const bool shortLead, const bool reported, const uint64_t late,
               const uint64_t sent)
    {
        if (!shortLead) shortSince_ = Time{};
        else if (shortSince_ == Time{}) shortSince_ = now;
        else if (now - shortSince_ >= kGiveUp) return true;

        if (!reported)
        {
            reportedSince_ = Time{};
            return false;
        }
        const bool counting = reportedSince_ != Time{};
        if (counting && now - reportedSince_ < kGiveUp) return false;
        const bool many = counting && late > lateBefore_
                       && (late - lateBefore_) * kFewPackets >= sent - sentBefore_;
        reportedSince_ = now;
        lateBefore_ = late;
        sentBefore_ = sent;
        return many;
    }

private:
    Time shortSince_{};
    Time reportedSince_{};
    uint64_t lateBefore_ = 0;
    uint64_t sentBefore_ = 0;
};

}
