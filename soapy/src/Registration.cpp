#include "Device.hpp"
#include "HardwareKey.hpp"
#include "Parse.hpp"
#include "RxTimeOffset.hpp"
#include "StreamArgs.hpp"
#include "UhdControls.hpp"
#include "UhdSerial.hpp"

#include <SoapySDR/Logger.hpp>
#include <SoapySDR/Registry.hpp>

namespace PlutoSky {

static bool isUhdLookup(const SoapySDR::Kwargs &args)
{
    const auto type = args.find("type");
    // SoapyUHD adds the marker when it searches without a driver, and type=soapy to
    // what it opens. A search with a driver and without that type looks like one of
    // a SoapySDR program and gets the board's own serial.
    return (type != args.end() && type->second == "soapy")
        || args.count("soapy_uhd_no_deeper") != 0;
}

static void addSerial(SoapySDR::Kwargs &found, const SoapySDR::Kwargs &args,
                      const std::string &serial)
{
    const bool uhd = isUhdLookup(args);
    found["serial"] = uhd ? uhdSerialAlias(serial) : serial;
    if (!uhd) return;
    found["plutosky_serial"] = serial;
    found[kUhdResourceArg] = uhdResource(serial, found["addr"], found["port"]);
}

/// Says why a UHD program that asked for this driver finds nothing. UHD itself says
/// only that there is no device.
static void explainNotFound(const SoapySDR::Kwargs &args, const std::string &reason)
{
    const auto driver = args.find("driver");
    if (isUhdLookup(args) && driver != args.end() && driver->second == kDriverKey)
        SoapySDR::log(SOAPY_SDR_WARNING, reason);
}

/// The name a program shows for a board, the same however the board was found.
static std::string boardLabel(const std::string &serial, const std::string &addr)
{
    return "PlutoSky " + serial + " " + addr;
}

static SoapySDR::KwargsList findPlutoSky(const SoapySDR::Kwargs &args)
{
    SoapySDR::KwargsList results;

    const auto driver = args.find("driver");
    if (driver != args.end() && driver->second != kDriverKey) return results;

    if (isUhdLookup(args) && namesSeveralBoards(args))
    {
        explainNotFound(args, "plutosky: one UHD device holds one board, so give addr or serial "
                              "without a number");
        return results;
    }

    const auto serialArg = args.find("serial");
    const std::string wantedSerial = serialArg != args.end() ? serialArg->second : std::string();

    const auto addrArg = args.find("addr");
    if (addrArg != args.end())
    {
        int port = kDefaultControlPort;
        const auto portArg = args.find("port");
        if (portArg != args.end())
        {
            try
            {
                port = static_cast<int>(parseInteger(portArg->second, "port", 1, 65535));
            }
            catch (const std::exception &error)
            {
                explainNotFound(args, std::string("plutosky: ") + error.what());
                return results;
            }
        }
        try
        {
            ControlClient probe(addrArg->second, port);
            const std::string serial = probe.info().serial;
            if (!serialMatches(wantedSerial, serial))
            {
                explainNotFound(args, "plutosky: the board at " + addrArg->second + " has serial " + serial
                                          + ", not " + wantedSerial);
                return results;
            }
            SoapySDR::Kwargs found;
            found["driver"] = kDriverKey;
            found["addr"] = addrArg->second;
            found["port"] = std::to_string(port);
            addSerial(found, args, serial);
            found["label"] = boardLabel(serial, addrArg->second);
            keepHardwareArg(found, args);
            keepRxTimeOffsetArg(found, args);
            keepStreamArgs(found, args);
            results.push_back(found);
        }
        catch (const std::exception &error)
        {
            // An unreachable explicit address is simply not a match.
            explainNotFound(args, error.what());
        }
        return results;
    }

    int discoveryPort = kDiscoveryPort;
    const auto discoveryArg = args.find("discovery_port");
    if (discoveryArg != args.end())
    {
        try
        {
            discoveryPort = static_cast<int>(
                parseInteger(discoveryArg->second, "discovery_port", 1, 65535));
        }
        catch (const std::exception &error)
        {
            explainNotFound(args, std::string("plutosky: ") + error.what());
            return results;
        }
    }

    for (const auto &reply : discover(kDiscoveryTimeoutUs, discoveryPort))
    {
        const std::string &serial = reply.reply.serial();
        if (!serialMatches(wantedSerial, serial)) continue;
        SoapySDR::Kwargs found;
        found["driver"] = kDriverKey;
        found["addr"] = reply.addr;
        found["port"] = std::to_string(reply.reply.control_port() != 0
                                           ? static_cast<int>(reply.reply.control_port())
                                           : kDefaultControlPort);
        addSerial(found, args, serial);
        found["version"] = reply.reply.version();
        found["mac"] = reply.reply.mac();
        found["label"] = boardLabel(serial, reply.addr);
        if (discoveryArg != args.end()) found["discovery_port"] = discoveryArg->second;
        keepHardwareArg(found, args);
        keepRxTimeOffsetArg(found, args);
        keepStreamArgs(found, args);
        results.push_back(found);
    }

    if (results.empty())
        explainNotFound(args, wantedSerial.empty()
                                  ? std::string("plutosky: no board answered the search")
                                  : "plutosky: no board with serial " + wantedSerial
                                        + " answered the search");
    return results;
}

static SoapySDR::Device *makePlutoSky(const SoapySDR::Kwargs &args)
{
    return new SoapyPlutoSky(args);
}

static SoapySDR::Registry registerPlutoSky(kDriverKey, &findPlutoSky, &makePlutoSky,
                                           SOAPY_SDR_ABI_VERSION);

}  // namespace PlutoSky
