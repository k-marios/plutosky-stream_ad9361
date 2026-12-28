#pragma once

#include <algorithm>
#include <cstdint>

namespace PlutoSky {

// Tells the packets of a receive run from those of the run before it. On a busy
// host, some of those can still be in the socket buffer when the stream starts
// again, and nothing but their time sets them apart. A packet that could belong
// to the new run passes. The clock is read between the runs, so it does not
// matter how it was set before that. Another client cannot set it afterwards:
// the board closes the stream first. Only if the board's sample clock drops out
// just then can packets of the new run count as left over, for no more than a
// second after the stop.
class LeftoverFilter {
public:
    // A run has stopped. What is left of it has all arrived by untilNs.
    void end(int64_t untilNs) { untilNs_ = untilNs; }

    // Before the next run starts, no sooner than startTicks, or 0 to start at
    // once. The board's clock was at boardTicks some time after readNs, and it
    // counts at rateHz. A run whose time has passed starts at once too.
    void begin(uint64_t startTicks, uint64_t boardTicks, int64_t readNs, double rateHz)
    {
        starting_ = true;
        firstTicks_ = std::max(startTicks, boardTicks);
        boardTicks_ = boardTicks;
        readNs_ = readNs;
        rateHz_ = rateHz;
    }

    // The board's clock may have changed, so the start says nothing any more.
    void forget() { starting_ = false; }

    // Takes the packets in the order they arrive in.
    bool isLeftover(uint64_t ticks, int64_t nowNs)
    {
        const bool leftover = starting_ && nowNs < untilNs_
                           && (ticks < firstTicks_ || ticks > latestTicks(nowNs));
        // Nothing is left over behind a packet of the new run.
        if (!leftover) starting_ = false;
        return leftover;
    }

private:
    // The latest time that the board's clock can have reached. A millisecond
    // more allows for clocks that differ.
    uint64_t latestTicks(int64_t nowNs) const
    {
        return boardTicks_ + static_cast<uint64_t>((nowNs - readNs_ + 1000000) * rateHz_ / 1e9);
    }

    int64_t untilNs_ = 0;
    bool starting_ = false;
    uint64_t firstTicks_ = 0;
    uint64_t boardTicks_ = 0;
    int64_t readNs_ = 0;
    double rateHz_ = 0;
};

}  // namespace PlutoSky
