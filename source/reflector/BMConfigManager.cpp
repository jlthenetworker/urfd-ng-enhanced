#include <map>
#include <set>
#include "MMDVMClientProtocol.h"
#include <openssl/sha.h>
#include <iomanip>
#include <fcntl.h>
#include <cerrno>
#include "BMConfigManager.h"
#include "Global.h"
#include <arpa/inet.h>
#include "ProtocolNames.h"
#include "MmdvmClientConfig.h"

#include <fstream>
#include <sstream>
#include <filesystem>
#include <regex>
#include <mutex>
#include <chrono>
#include <algorithm>
#include <cctype>
#include <locale>
#include <unistd.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <signal.h>

namespace fs = std::filesystem;
using json = nlohmann::json;

static std::mutex bmConfigMutex;

std::mutex &BMConfigMutex()
{
    return bmConfigMutex;
}


static json BMError(const std::string &message)
{
    return {
        {"status", "error"},
        {"message", message}
    };
}

static json BMOk(const std::string &message)
{
    return {
        {"status", "ok"},
        {"message", message}
    };
}
static bool BMWriteFile(const std::string &path,
                        const std::string &content, const struct stat *metadata = nullptr)
{
    int fd = open(path.c_str(),
                  O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW,
                  0600);

    if (fd < 0)
        return false;

    size_t offset = 0;
    bool ok = true;

    while (offset < content.size())
    {
        ssize_t n = write(fd,
                          content.data() + offset,
                          content.size() - offset);

        if (n < 0 && errno == EINTR)
            continue;

        if (n <= 0)
        {
            ok = false;
            break;
        }

        offset += static_cast<size_t>(n);
    }

    if (ok && metadata && (fchown(fd, metadata->st_uid, metadata->st_gid) != 0 ||
                          fchmod(fd, metadata->st_mode & 0777) != 0))
        ok = false;

    if (fsync(fd) != 0)
        ok = false;

    if (close(fd) != 0)
        ok = false;

    if (!ok)
        unlink(path.c_str());

    return ok;
}

static bool BMValidateFile(const std::string &path)
{
    pid_t pid = fork();

    if (pid < 0)
        return false;

    if (pid == 0)
    {
        // Native diagnostics can include malformed INI values. Never forward
        // them to the public administration log.
        const int nullfd = open("/dev/null", O_WRONLY);
        if (nullfd < 0 || dup2(nullfd, STDOUT_FILENO) < 0 || dup2(nullfd, STDERR_FILENO) < 0)
            _exit(126);
        if (nullfd > STDERR_FILENO) close(nullfd);
        execl("/usr/local/bin/urfd-inicheck",
              "urfd-inicheck", "-q",
              path.c_str(),
              static_cast<char *>(nullptr));

        _exit(127);
    }

    int status = 0;
    pid_t result;

    do
    {
        result = waitpid(pid, &status, 0);
    }
    while (result < 0 && errno == EINTR);

    return result == pid &&
           WIFEXITED(status) &&
           WEXITSTATUS(status) == 0;
}

static bool BMValidName(const std::string &name)
{
    static const std::regex pattern(
        R"(^MMDVMClient(\.[A-Za-z0-9_-]{1,24})?$)"
    );

    return std::regex_match(name, pattern);
}

static std::string BMTrim(const std::string &s)
{
    const auto first = s.find_first_not_of(" \t\r\n\v\f");

    if (first == std::string::npos)
        return "";

    return s.substr(first,
        s.find_last_not_of(" \t\r\n\v\f") - first + 1);
}

static bool BMSectionName(const std::string &line,
                          std::string &name)
{
    auto text = BMTrim(line);

    if (text.empty() || text.front() != '[')
        return false;

    auto end = text.find(']');

    if (end == std::string::npos)
        return false;

    name = BMTrim(text.substr(1, end - 1));
    return true;
}

static bool BMReadFile(const std::string &path,
                       std::string &content)
{
    std::ifstream input(path, std::ios::binary);

    if (!input)
        return false;

    std::ostringstream buffer;
    buffer << input.rdbuf();

    if (input.bad())
        return false;

    content = buffer.str();
    return true;
}


enum class BMCommitMode { legacy, listenerAutolink };

static json BMCommitConfig(
    const std::string &path,
    const std::string &original,
    const std::string &updated, BMCommitMode mode = BMCommitMode::legacy)
{
    if (original == updated)
        return BMOk("No configuration changes needed");

    struct stat st {};

    if (lstat(path.c_str(), &st) != 0 ||
        !S_ISREG(st.st_mode) ||
        st.st_uid != 0 ||
        (st.st_mode & 0077) != 0)
    {
        return BMError("Unsafe configuration permissions");
    }

    const auto stamp =
        std::chrono::system_clock::now()
        .time_since_epoch().count();

    const std::string suffix =
        std::to_string(getpid()) + "." +
        std::to_string(stamp);

    const std::string temp =
        path + ".pending." + suffix;

    const std::string backup =
        path + ".backup." + suffix;

    if (!BMWriteFile(temp, updated, mode == BMCommitMode::listenerAutolink ? &st : nullptr))
        return BMError("Unable to write candidate configuration");

    if (!BMValidateFile(temp))
    {
        unlink(temp.c_str());
        return BMError(
            "Configuration validation failed. "
            "Original configuration unchanged");
    }

    std::string current;

    if (!BMReadFile(path, current) || current != original)
    {
        unlink(temp.c_str());
        return BMError(
            "Configuration changed during editing. "
            "Refresh and try again");
    }

    if (!BMWriteFile(backup, original))
    {
        unlink(temp.c_str());
        return BMError("Unable to create configuration backup");
    }

    // AdminSocket holds the shared host transaction lock across this save.
    // Recheck after backup I/O to narrow the race with editors that ignore it;
    // POSIX rename does not atomically compare and replace the destination.
    if (mode == BMCommitMode::listenerAutolink)
    {
        struct stat latest {};
        if (!BMReadFile(path, current) || current != original ||
            lstat(path.c_str(), &latest) != 0 ||
            latest.st_dev != st.st_dev || latest.st_ino != st.st_ino ||
            latest.st_mode != st.st_mode || latest.st_uid != st.st_uid || latest.st_gid != st.st_gid ||
            latest.st_ctim.tv_sec != st.st_ctim.tv_sec || latest.st_ctim.tv_nsec != st.st_ctim.tv_nsec)
        {
            unlink(temp.c_str());
            unlink(backup.c_str());
            return BMError("Configuration changed during editing. Refresh and try again");
        }
    }

    if (rename(temp.c_str(), path.c_str()) != 0)
    {
        unlink(temp.c_str());
        return BMError("Unable to replace configuration");
    }

    const auto parent = fs::path(path).parent_path();
    int dirfd = open(parent.empty() ? "." : parent.c_str(), O_RDONLY | O_DIRECTORY);
    int syncStatus = -1;
    if (dirfd >= 0)
    {
        do { syncStatus = fsync(dirfd); } while (syncStatus != 0 && errno == EINTR);
        close(dirfd);
    }
    if (syncStatus != 0 && mode == BMCommitMode::listenerAutolink)
    {
        auto result = BMError(std::string("Configuration replaced, but crash durability is uncertain: ") +
            (dirfd < 0 ? "unable to open the parent directory." : "unable to sync the parent directory.") +
            " Refresh saved settings and check the INI and backup before retrying or restarting. No restart was requested.");
        result["durability_uncertain"] = true;
        return result;
    }

    return BMOk(
        "Configuration saved and backed up. "
        "Reload or restart required");
}



static std::string BMRevision(const std::string &content)
{
    unsigned char digest[SHA256_DIGEST_LENGTH];

    SHA256(
        reinterpret_cast<const unsigned char *>(content.data()),
        content.size(),
        digest);

    std::ostringstream out;

    for (unsigned char b : digest)
        out << std::hex << std::setw(2)
            << std::setfill('0') << unsigned(b);

    return out.str();
}


static std::string BMAdminEnableConflict(const std::string &path, const std::string &name);

json BMConfigSetDisabled(const json &cmd)
{
    std::lock_guard<std::mutex> lock(bmConfigMutex);

    const auto name = cmd.value("name", std::string());
    const bool disabled = cmd.value("disabled", false);

    if (!BMValidName(name))
        return BMError("Invalid client name");

    const auto path = g_Reflector.GetConfigPath();

    std::string original;

    if (!BMReadFile(path, original))
        return BMError("Cannot read configuration");

    std::istringstream input(original);
    std::ostringstream output;

    std::string line, section;
    bool found = false;
    bool written = false;

    const std::string setting =
        std::string("AdminDisabled = ") +
        (disabled ? "true" : "false");

    while (std::getline(input, line))
    {
        std::string header;

        if (BMSectionName(line, header))
        {
            if (section == name && !written)
            {
                output << setting << "\n";
                written = true;
            }

            section = header;

            if (section == name)
            {
                if (found)
                    return BMError("Duplicate client section");

                found = true;
            }
        }

        if (section == name)
        {
            const auto eq = line.find('=');

            if (eq != std::string::npos &&
                BMTrim(line.substr(0, eq)) == "AdminDisabled")
            {
                if (!written)
                    output << setting << "\n";

                written = true;
                continue;
            }
        }

        output << line << "\n";
    }

    if (section == name && !written)
        output << setting << "\n";

    if (!found)
        return BMError("Client configuration not found");

    if (!disabled)
    {
        auto conflict = BMAdminEnableConflict(path, name);
        if (!conflict.empty())
            return BMError(conflict);
    }

    return BMCommitConfig(path, original, output.str());
}

enum class BMInheritance { None, Named, Additional, WithMaster };

// Public fields only. Secret values are read separately for presence and never
// enter the settings response. The inheritance rules mirror Configure.cpp and
// MMDVMClientProtocol.cpp; the editor never persists a fallback on its own.
static const std::map<std::string, BMInheritance> BMClientEditorFields{
    {"MasterAddress", BMInheritance::Named}, {"MasterPort", BMInheritance::Named},
    {"Network", BMInheritance::WithMaster}, {"LocalPort", BMInheritance::None},
    {"Callsign", BMInheritance::Named}, {"Latitude", BMInheritance::Additional},
    {"Longitude", BMInheritance::Additional}, {"Location", BMInheritance::Additional},
    {"Description", BMInheritance::Additional}, {"URL", BMInheritance::Additional},
    {"RxFreq", BMInheritance::Additional}, {"TxFreq", BMInheritance::Additional},
    {"Software", BMInheritance::Named}, {"Firmware", BMInheritance::Named},
    {"FallbackDmrId", BMInheritance::Named}, {"BlockProtocols", BMInheritance::None}
};

using BMClientOverrides = std::map<std::string, std::string>;
using BMClientSections = std::map<std::string, BMClientOverrides>;
static constexpr char BMIniWhitespace[] = " \t\r\n\v\f";

static bool BMIsSecret(const std::string &key)
{
    return key == "Password" || key == "BrandMeisterApiKey";
}

static std::string BMIniTrim(const std::string &text)
{
    const auto begin = text.find_first_not_of(BMIniWhitespace);
    return begin == std::string::npos ? std::string() :
        text.substr(begin, text.find_last_not_of(BMIniWhitespace) - begin + 1);
}

// Like the native parser, trim the line, but not inside the section brackets.
static bool BMClientIniHeader(const std::string &line, std::string &name)
{
    const auto text = BMIniTrim(line);
    if (text.size() < 3 || text.front() != '[')
        return false;
    const auto end = text.find(']');
    name = text.substr(1, end == std::string::npos ? end : end - 1);
    return true;
}

static std::string BMClientIniKey(const std::string &line)
{
    const auto text = BMIniTrim(line);
    if (text.size() < 3 || text.front() == '#' || text.front() == ';')
        return {};
    const auto eq = text.find('=');
    return eq == std::string::npos ? std::string() : BMIniTrim(text.substr(0, eq));
}

static std::string BMClientIniValue(const std::string &line)
{
    const auto start = line.find('=') + 1;
    const auto comment = line.find('#', start);
    return BMIniTrim(line.substr(start, comment == std::string::npos ? comment : comment - start));
}

static bool BMIsNamedClient(const std::string &name)
{
    return name.size() > 12 && name.compare(0, 12, "MMDVMClient.") == 0;
}

static BMClientSections BMReadClientSections(const std::string &content)
{
    BMClientSections sections;
    std::istringstream input(content);
    std::string line;
    BMClientOverrides *settings = nullptr;
    while (std::getline(input, line))
    {
        std::string name;
        if (BMClientIniHeader(line, name))
        {
            settings = MmdvmClientInstance(name) || BMIsNamedClient(name) ? &sections[name] : nullptr;
            continue;
        }
        if (!settings)
            continue;
        const auto key = BMClientIniKey(line);
        if (BMClientEditorFields.count(key) || BMIsSecret(key))
            (*settings)[key] = BMClientIniValue(line);
    }
    return sections;
}

static const std::string *BMOverride(const BMClientSections &sections,
                                     const std::string &name, const std::string &key)
{
    const auto client = sections.find(name);
    if (client != sections.end())
    {
        const auto entry = client->second.find(key);
        if (entry != client->second.end())
            return &entry->second;
    }
    return nullptr;
}

static std::string BMResolvedField(const BMClientSections &sections, const std::string &name,
                                   const std::string &key, BMInheritance inheritance)
{
    if (const auto *own = BMOverride(sections, name, key))
        return *own;
    const bool named = BMIsNamedClient(name);
    if ((inheritance == BMInheritance::Named && named) ||
        (inheritance == BMInheritance::Additional && name != "MMDVMClient") ||
        (inheritance == BMInheritance::WithMaster && named && !BMOverride(sections, name, "MasterAddress")))
    {
        if (const auto *base = BMOverride(sections, "MMDVMClient", key))
            return *base;
    }
    return {};
}

static std::string BMEffectiveNetwork(const BMClientSections &sections, const std::string &name)
{
    return MmdvmClientNetwork(BMResolvedField(sections, name, "Network", BMInheritance::WithMaster),
                              BMResolvedField(sections, name, "MasterAddress", BMInheritance::Named));
}

static bool BMDnsDomain(const std::string &host, const std::string &domain)
{
    return host == domain || (host.size() > domain.size() &&
        host.compare(host.size() - domain.size() - 1, domain.size() + 1, "." + domain) == 0);
}

// The editor knows these master domains and aliases without changing runtime inference.
static const char *BMKnownMasterFamily(std::string host)
{
    host = MmdvmClientNetwork(host, "");
    if (!host.empty() && host.back() == '.')
        host.pop_back(); // recognize an existing DNS name ending in a root label
    if (BMDnsDomain(host, "brandmeister.network") || host == "3102.repeater.net" ||
        host == "3103.repeater.net" || host == "3104.repeater.net")
        return "brandmeister.network";
    return BMDnsDomain(host, "amcomm.network") ? "amcomm.network" : nullptr;
}

static bool BMMasterNetworkConflict(const std::string &host, const std::string &network)
{
    const auto *family = BMKnownMasterFamily(host);
    return family && MmdvmClientNetwork(network, host) != family;
}

static std::string BMOverlapNetwork(const std::string &host, const std::string &network)
{
    const auto configured = MmdvmClientNetwork(network, "");
    // An explicit private identity is used at runtime even on a known host.
    if (!configured.empty() && configured != "brandmeister.network" && configured != "amcomm.network")
        return configured;
    // A contradictory preset label cannot hide the known master family.
    const auto *family = BMKnownMasterFamily(host);
    return family ? family : MmdvmClientNetwork(configured, host);
}

static constexpr unsigned BMMaxWireFrequency = 999999999;

static bool BMUnsignedInRange(const std::string &value, unsigned long long low, unsigned long long high)
{
    if (value.empty() || value.size() > 10 || value.find_first_not_of("0123456789") != std::string::npos)
        return false;
    const auto number = std::stoull(value);
    return low <= number && number <= high;
}

static bool BMMasterAddress(const std::string &value)
{
    unsigned char bytes[16] {};
    if (inet_pton(AF_INET, value.c_str(), bytes) == 1 || inet_pton(AF_INET6, value.c_str(), bytes) == 1)
        return true;
    // inet_pton caught canonical IP literals; don't accept malformed or
    // abbreviated IPv4 as a DNS name. A hostname is not resolved on save.
    static const std::regex dns(R"([A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*)");
    return value.size() <= 253 && value.find_first_not_of("0123456789.") != std::string::npos &&
        std::regex_match(value, dns);
}

static bool BMClientUrl(const std::string &value)
{
    // An HTTP(S) URL with a hostname/IP and optional port; credentials and
    // fragments do not belong in the repeater's published URL.
    static const std::regex url(R"(https?://(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(?::([0-9]{1,5}))?([/?][!-~]*)?)");
    std::smatch parts;
    if (value.find_first_of("<>\"{}|\\^`") != std::string::npos || !std::regex_match(value, parts, url))
        return false;
    auto host = parts[1].str();
    if (host.front() == '[')
        host = host.substr(1, host.size() - 2);
    return BMMasterAddress(host) && (!parts[2].matched || BMUnsignedInRange(parts[2], 1, 65535));
}

static bool BMClientBlockList(const std::string &value, const json &data)
{
    for (size_t start = 0;;)
    {
        const auto comma = value.find(',', start);
        const auto token = BMIniTrim(value.substr(start, comma == std::string::npos ? comma : comma - start));
        const bool numbered = token.size() == 12 && token.compare(0, 11, "MMDVMClient") == 0 &&
            token[11] >= '1' && token[11] <= '0' + MMDVMCLI_MAX_INSTANCES;
        if (!numbered && !ProtocolNames().count(token))
        {
            bool named = false;
            for (unsigned n = 2; n <= MMDVMCLI_MAX_INSTANCES && !named; ++n)
            {
                const auto name = data.value(MmdvmClientNameKey(n), std::string());
                named = !name.empty() && MmdvmClientNetwork(name, "") == MmdvmClientNetwork(token, "");
            }
            if (!named)
                return false;
        }
        if (comma == std::string::npos)
            return true;
        start = comma + 1;
    }
}

// Return expectations rather than the input, even for a non-secret field.
static const char *BMClientValueError(const std::string &key, const std::string &value, const json &data)
{
    // BrandMeister v2 keys are JWTs and can exceed the generic field limit.
    if (key == "BrandMeisterApiKey")
        return value.size() <= 4096 && std::all_of(value.begin(), value.end(), [](unsigned char c) {
            return c >= 33 && c <= 126 && c != '#' && c != ';';
        }) ? nullptr : "enter at most 4096 printable ASCII characters without spaces, # or ;";
    if (value.size() > 512 || BMIniTrim(value) != value ||
        std::any_of(value.begin(), value.end(), [](unsigned char c) {
            return c < 32 || c == 127 || c == '#' || c == ';';
        }) || value.find("\xe2\x80\xa8") != std::string::npos || // Unicode line separator
        value.find("\xe2\x80\xa9") != std::string::npos)      // Unicode paragraph separator
        return "use a bounded single line without surrounding whitespace, control characters, # or ;";
    for (size_t pos = 0; (pos = value.find('\xc2', pos)) != std::string::npos; ++pos)
    {
        if (pos + 1 < value.size())
        {
            const auto c = static_cast<unsigned char>(value[pos + 1]);
            if (c >= 0x80 && c <= 0x9f)
                return "control characters are not permitted";
        }
    }
    if (key == "MasterAddress")
        return BMMasterAddress(value) ? nullptr : "enter a hostname, IPv4 or unbracketed IPv6 address";
    if (key == "MasterPort")
        return BMUnsignedInRange(value, 1024, 65535) ? nullptr : "enter an integer from 1024 to 65535";
    if (key == "Callsign")
    {
        static const std::regex callsign(R"([A-Za-z0-9][A-Za-z0-9/-]{0,7})");
        return std::regex_match(value, callsign) ? nullptr : "enter a callsign of up to 8 letters, digits, hyphens or slashes";
    }
    if (value.empty())
        return nullptr; // remove an optional override; blank secrets are not edits
    if (key == "Network")
    {
        static const std::regex identifier(R"([A-Za-z0-9][A-Za-z0-9._-]{0,127})");
        return std::regex_match(value, identifier) || BMMasterAddress(value) ? nullptr :
            "enter a network identifier (letters, digits, dots, hyphens or underscores) or an IP address";
    }
    if (key == "LocalPort")
        return BMUnsignedInRange(value, 0, 65535) ? nullptr : "enter an integer from 0 to 65535";
    if (key == "FallbackDmrId")
        return BMUnsignedInRange(value, 0, 999999999) ? nullptr : "enter an integer from 0 to 999999999";
    if (key == "RxFreq" || key == "TxFreq")
        return BMUnsignedInRange(value, 40000000, BMMaxWireFrequency) ? nullptr :
            "enter a frequency in Hz from 40000000 to 999999999 (nine digits on the wire)";
    if (key == "Latitude" || key == "Longitude")
    {
        static const std::regex decimal(R"([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))");
        if (value.size() <= 24 && std::regex_match(value, decimal))
        {
            std::istringstream input(value);
            input.imbue(std::locale::classic());
            long double angle;
            const int bound = key == "Latitude" ? 90 : 180;
            if ((input >> angle) && -bound <= angle && angle <= bound)
                return nullptr;
        }
        return key == "Latitude" ? "enter a decimal from -90 to 90" : "enter a decimal from -180 to 180";
    }
    if (key == "BlockProtocols")
        return BMClientBlockList(value, data) ? nullptr : "enter a comma-separated list of known protocols or client names";
    if (key == "URL")
        return value.size() <= 124 && BMClientUrl(value) ? nullptr : "enter an HTTP(S) URL of at most 124 bytes";
    if (key == "Location")
        return value.size() <= 20 ? nullptr : "enter at most 20 bytes";
    if (key == "Description")
        // Keep the full description in the INI; RPTC sends its first 19 bytes.
        return value.size() <= 120 ? nullptr : "enter at most 120 bytes (only the first 19 are sent to the master)";
    if (key == "Software" || key == "Firmware")
        return value.size() <= 40 ? nullptr : "enter at most 40 bytes";
    if (key == "Password")
        return value.size() <= 128 && std::all_of(value.begin(), value.end(), [](unsigned char c) { return c <= 126; }) ?
            nullptr : "enter at most 128 printable ASCII characters";

    return "unsupported setting";
}

static json BMMissingClientSettings(const BMClientSections &sections, const std::string &name)
{
    auto missing = json::array();
    for (const std::string key : {"MasterAddress", "MasterPort", "Callsign"})
    {
        const auto value = BMResolvedField(sections, name, key, BMInheritance::Named);
        if (BMClientValueError(key, value, json::object()))
            missing.push_back(key);
    }
    if (BMResolvedField(sections, name, "Password", BMInheritance::Named).empty())
        missing.push_back("Password");
    return missing;
}

static bool BMCrossNetwork(const std::string &a, const std::string &b)
{
    return (a == "brandmeister.network" && b == "amcomm.network") ||
           (a == "amcomm.network" && b == "brandmeister.network");
}

static bool BMExclusiveNetwork(const std::string &network)
{
    return network != "brandmeister.network" && network != "amcomm.network";
}

static bool BMModuleConflict(const std::string &a, const std::string &b)
{
    return BMExclusiveNetwork(a) || BMExclusiveNetwork(b) || BMCrossNetwork(a, b);
}

static std::string BMModuleConflictMessage(char module, const std::string &a, const std::string &b)
{
    const auto subject = "Module " + std::string(1, module);
    if (BMExclusiveNetwork(a) || BMExclusiveNetwork(b))
        return "Custom network module conflict: " + subject + " must be exclusive to one enabled client";
    return "Cross-network module conflict: " + subject + " would be assigned to both " + a + " and " + b;
}

static std::string BMSavedOverlapNetwork(const json &data, unsigned instance)
{
    const auto ck = MmdvmClientKeys(instance);
    return BMOverlapNetwork(data.value(ck.address, std::string()), data.value(ck.network, std::string()));
}

static std::set<char> BMClientModules(const json &data, unsigned instance)
{
    std::set<char> modules;
    const auto prefix = MmdvmClientPrefix(instance) + "TG";
    for (auto it = data.begin(); it != data.end(); ++it)
    {
        if (it.key().compare(0, prefix.size(), prefix) != 0 || !it.value().is_string())
            continue;
        const auto &mapping = it.value().get_ref<const std::string &>();
        if (!mapping.empty())
            modules.insert(mapping.front());
    }
    return modules;
}

static std::string BMNewAssignmentConflict(const json &data, const std::string &name,
                                           const std::string &network, const std::set<char> &modules)
{
    for (unsigned n = 1; n <= MMDVMCLI_MAX_INSTANCES; ++n)
    {
        if (!data.value(MmdvmClientKeys(n).enable, false) ||
            data.value(MmdvmClientNameKey(n), MmdvmClientDefaultName(n)) == name)
            continue;
        // Enable reserves the mapping even while administratively suspended.
        const auto other = BMSavedOverlapNetwork(data, n);
        if (!BMModuleConflict(network, other))
            continue;
        for (const auto module : BMClientModules(data, n))
            if (modules.count(module))
                return BMModuleConflictMessage(module, network, other);
    }
    return {};
}

static std::string BMAdminEnableConflict(const std::string &path, const std::string &name)
{
    CConfigure saved;
    if (saved.ReadData(path))
        return "Unable to read saved configuration";
    const auto data = saved.GetDataCopy();
    for (unsigned n = 1; n <= MMDVMCLI_MAX_INSTANCES; ++n)
    {
        if (data.value(MmdvmClientNameKey(n), MmdvmClientDefaultName(n)) != name)
            continue;
        if (!data.value(MmdvmClientKeys(n).enable, false) ||
            !data.value(MmdvmClientPrefix(n) + "AdminDisabled", false))
            return {};
        return BMNewAssignmentConflict(data, name, BMSavedOverlapNetwork(data, n), BMClientModules(data, n));
    }
    return "Client configuration not found";
}

static json BMEffectiveFrequencyError(const std::string &field)
{
    return BMError("Effective " + field + " must fit the nine-digit MMDVM field; set a compatible frequency");
}

static bool BMIsTalkgroup(const std::string &key)
{
    return key.size() > 2 && key.compare(0, 2, "TG") == 0 &&
        key.find_first_not_of("0123456789", 2) == std::string::npos;
}

static json BMSaveExistingClient(const std::string &path, const std::string &original, const json &data,
                                const std::string &name, const std::string &id, const std::string &tgKey,
                                char module, int ts, bool enabled, BMClientOverrides edits)
{
    size_t headerEnd = 0;
    std::string newline;
    std::string oldTg;
    std::map<std::string, unsigned> seen;
    bool inside = false;
    for (size_t pos = 0; pos < original.size();)
    {
        const auto nl = original.find('\n', pos);
        const auto end = nl == std::string::npos ? original.size() : nl + 1;
        const auto line = original.substr(pos, end - pos);
        std::string section;
        if (BMClientIniHeader(line, section))
        {
            inside = section == name;
            if (inside)
            {
                if (headerEnd)
                    return BMError("Duplicate client section");
                headerEnd = end;
                newline = nl != std::string::npos && nl > pos && original[nl - 1] == '\r' ? "\r\n" : "\n";
            }
        }
        else if (inside)
        {
            const auto key = BMClientIniKey(line);
            if (key == "TS1" || key == "TS2")
                return BMError("Client uses advanced timeslot mappings. Editing is not supported yet");
            if (key.size() > 2 && key.compare(0, 2, "TG") == 0 && !BMIsTalkgroup(key))
            {
                // The runtime accepts a numeric prefix in legacy TG keys.
                const auto suffix = BMIniTrim(key.substr(2));
                const auto first = suffix.find_first_not_of("+-");
                if (first != std::string::npos && std::isdigit(static_cast<unsigned char>(suffix[first])))
                    return BMError("Client uses a nonstandard talkgroup key. Editing is not supported yet");
            }
            if (BMIsTalkgroup(key))
            {
                if (!oldTg.empty())
                    return BMError("Client has multiple static talkgroups. Editing is not supported yet");
                oldTg = key;
            }
            if (!key.empty())
                ++seen[key];
        }
        pos = end;
    }
    if (!headerEnd)
        return BMError("Client not found");

    const auto before = BMReadClientSections(original);
    auto after = before;
    for (const auto &edit : edits)
    {
        if (edit.second.empty())
            after[name].erase(edit.first);
        else
            after[name][edit.first] = edit.second;
    }
    if (enabled)
    {
        const auto missing = BMMissingClientSettings(after, name);
        if (!missing.empty())
        {
            std::string fields;
            for (const auto &field : missing)
                fields += (fields.empty() ? "" : ", ") + field.get<std::string>();
            return BMError("Set the required client settings before enabling: " + fields);
        }
    }

    // A primary settings change can also move inheriting named clients to a
    // different network, even if the primary itself is disabled.
    struct Assignment
    {
        std::string beforeNetwork, afterNetwork;
        std::set<char> beforeModules, afterModules;
    };
    std::vector<Assignment> assignments;
    bool targetFound = false;
    const auto newPort = edits.find("MasterPort");
    const auto newPassword = edits.find("Password");
    const auto normalizedField = [](const BMClientSections &sections, const std::string &clientName,
                                    const std::string &key, BMInheritance inheritance) {
        return MmdvmClientNetwork(BMResolvedField(sections, clientName, key, inheritance), "");
    };
    const auto primaryKeys = MmdvmClientKeys(1);
    const bool editingPrimary = name == "MMDVMClient";
    const unsigned requestedPort = newPort == edits.end() ? 0U : std::stoul(newPort->second);
    const auto primaryPort = editingPrimary && requestedPort != 0U ? requestedPort : data.value(primaryKeys.port, 0U);
    const auto primaryAddress = normalizedField(after, "MMDVMClient", "MasterAddress", BMInheritance::Named);
    const bool rotatingPrimaryPassword = editingPrimary && newPassword != edits.end() &&
        !newPassword->second.empty() && newPassword->second != BMResolvedField(before, name, "Password", BMInheritance::Named);
    edits["Enable"] = enabled ? "true" : "false";
    edits[tgKey] = std::string(1, module) + ",TS" + std::to_string(ts);
    if (!oldTg.empty() && oldTg != tgKey)
        edits[oldTg] = "";
    for (unsigned n = 1; n <= MMDVMCLI_MAX_INSTANCES; ++n)
    {
        const auto ck = MmdvmClientKeys(n);
        const auto nameKey = MmdvmClientNameKey(n);
        const auto currentName = data.value(nameKey, MmdvmClientDefaultName(n));
        const bool target = currentName == name;
        if (!target && !data.contains(nameKey) && !data.contains(ck.enable))
            continue;

        const auto oldAddress = normalizedField(before, currentName, "MasterAddress", BMInheritance::Named);
        const auto address = normalizedField(after, currentName, "MasterAddress", BMInheritance::Named);
        // The parser already resolved each saved port to a number. Named
        // clients may inherit the port even when they own their address.
        const bool inheritsPort = BMIsNamedClient(currentName) && !BMOverride(after, currentName, "MasterPort");
        const auto oldPort = data.value(ck.port, 0U);
        const auto port = inheritsPort ? primaryPort : (target && requestedPort != 0U ? requestedPort : oldPort);
        const bool portChanged = requestedPort != 0U && port != oldPort;
        if ((address != oldAddress || portChanged) &&
            !BMResolvedField(before, currentName, "Password", BMInheritance::Named).empty())
        {
            if (!target)
                return BMError("Give other named clients with a saved Password their own MasterAddress and MasterPort before changing the primary master endpoint");
            if (newPassword == edits.end() || newPassword->second.empty())
                return BMError("Enter a Password explicitly when changing the client master endpoint");
        }
        if (!target && rotatingPrimaryPassword && BMIsNamedClient(currentName) &&
            !BMOverride(after, currentName, "Password") && (address != primaryAddress || port != primaryPort))
            return BMError("Give named clients on different master endpoints their own Password before changing the primary Password");

        const auto oldConfiguredNetwork = normalizedField(before, currentName, "Network", BMInheritance::WithMaster);
        const auto configuredNetwork = normalizedField(after, currentName, "Network", BMInheritance::WithMaster);
        const bool wasEnabled = data.value(ck.enable, false);
        const bool newlyEnabled = target && enabled && !wasEnabled;
        if ((address != oldAddress || configuredNetwork != oldConfiguredNetwork || newlyEnabled) &&
            BMMasterNetworkConflict(address, configuredNetwork))
            return BMError("Network must match the known master domain for the client or a client inheriting the change");

        // RPTC uses the local frequency, then the primary's, then a wire-safe
        // default. Use the parser's numeric values unless that source is edited.
        const auto invalidFrequency = [&](const char *key, const std::string &own, const std::string &shared) {
            const auto previous = data.value(own, data.value(shared, 0U));
            const bool useOwn = BMOverride(after, currentName, key) != nullptr;
            const auto edit = edits.find(key);
            const auto proposed = (useOwn ? target : editingPrimary) && edit != edits.end()
                ? (edit->second.empty() ? 0U : std::stoul(edit->second))
                : data.value(useOwn ? own : shared, 0U);
            return proposed > BMMaxWireFrequency && (proposed != previous || newlyEnabled);
        };
        if (invalidFrequency("RxFreq", ck.rxfreq, primaryKeys.rxfreq))
            return BMEffectiveFrequencyError("RxFreq");
        if (invalidFrequency("TxFreq", ck.txfreq, primaryKeys.txfreq))
            return BMEffectiveFrequencyError("TxFreq");

        if (target)
        {
            targetFound = true;
            // Do not turn an unchanged suffix or name-derived DMR ID into an override.
            if (data.value(ck.dmrid, 0U) != std::stoul(id))
                edits["DmrId"] = id;
        }
        if (!(target ? enabled : wasEnabled))
            continue;
        auto oldModules = wasEnabled ? BMClientModules(data, n) : std::set<char>{};
        auto modules = target ? std::set<char>{module} : oldModules;
        assignments.push_back({BMOverlapNetwork(oldAddress, oldConfiguredNetwork),
                               BMOverlapNetwork(address, configuredNetwork),
                               std::move(oldModules), std::move(modules)});
    }
    if (!targetFound)
        return BMError("Client not found");
    for (size_t i = 0; i < assignments.size(); ++i)
    {
        for (size_t j = i + 1; j < assignments.size(); ++j)
        {
            const auto &a = assignments[i], &b = assignments[j];
            if (!BMModuleConflict(a.afterNetwork, b.afterNetwork))
                continue;
            // Reject a newly shared module, not an unrelated save on a legacy overlap.
            const bool unchangedConflict = (a.beforeNetwork == a.afterNetwork && b.beforeNetwork == b.afterNetwork) ||
                (BMCrossNetwork(a.beforeNetwork, b.beforeNetwork) && BMCrossNetwork(a.afterNetwork, b.afterNetwork));
            for (const char m : a.afterModules)
                if (b.afterModules.count(m) &&
                    !(unchangedConflict && a.beforeModules.count(m) && b.beforeModules.count(m)))
                    return BMError(BMModuleConflictMessage(m, a.afterNetwork, b.afterNetwork));
        }
    }

    std::string extra;
    for (const auto &edit : edits)
    {
        if (seen[edit.first] > 1)
            return BMError("Duplicate client setting; edit refused");
        if (seen[edit.first] == 0 && !edit.second.empty())
            extra += edit.first + " = " + edit.second + newline;
    }

    // Keep untouched bytes (including non-target sections and EOF) and retain
    // the whitespace and inline comment of assignments whose values change.
    std::string updated;
    inside = false;
    for (size_t pos = 0; pos < original.size();)
    {
        const auto nl = original.find('\n', pos);
        const auto end = nl == std::string::npos ? original.size() : nl + 1;
        auto line = original.substr(pos, end - pos);
        pos = end;
        std::string section;
        if (BMClientIniHeader(line, section))
        {
            inside = end == headerEnd;
            updated += line;
            if (inside && !extra.empty())
            {
                if (nl == std::string::npos)
                    updated += newline;
                updated += extra;
            }
            continue;
        }
        if (inside)
        {
            const auto edit = edits.find(BMClientIniKey(line));
            if (edit != edits.end())
            {
                const auto start = line.find('=') + 1;
                const auto comment = line.find('#', start);
                if (edit->second.empty())
                {
                    if (comment != std::string::npos)
                        updated += line.substr(0, line.find_first_not_of(BMIniWhitespace)) + line.substr(comment);
                    continue;
                }
                const auto sep = comment == std::string::npos ? line.size() : comment;
                auto first = start;
                while (first < sep && line[first] != '\r' && line[first] != '\n' &&
                       std::isspace(static_cast<unsigned char>(line[first])))
                    ++first;
                auto last = sep;
                while (last > first && std::isspace(static_cast<unsigned char>(line[last - 1])))
                    --last;
                if (first == last && comment != std::string::npos)
                    line.insert(first, edit->second + " ");
                else
                    line.replace(first, last - first, edit->second);
            }
        }
        updated += line;
    }
    return BMCommitConfig(path, original, updated);
}

json BMConfigSave(const json &cmd)
{
    std::lock_guard<std::mutex> lock(bmConfigMutex);

    const auto name = cmd.value("name", std::string());
    const auto id = cmd.value("dmrid", std::string());
    const auto tg = cmd.value("tg", std::string());
    const auto module = cmd.value("module", std::string());
    const int ts = cmd.value("ts", 2);
    const bool enabled = cmd.value("enabled", true);
    const bool create = cmd.value("create", false);

    const auto requestedNetwork = create
        ? cmd.value("network", std::string("brandmeister.network")) : std::string();

    const bool custom = create && requestedNetwork == "custom";
    if (create && !custom && requestedNetwork != "brandmeister.network" &&
        requestedNetwork != "amcomm.network")
        return BMError("Unsupported DMR network");

    const bool ownMaster = custom || requestedNetwork == "amcomm.network";
    const auto field = [&](const char *key) {
        return cmd.contains(key) && cmd[key].is_string()
            ? cmd.value(key, std::string()) : std::string();
    };
    std::string network = requestedNetwork, customMaster, customPort;
    if (custom)
    {
        network = MmdvmClientNetwork(field("custom_network"), "");
        static const std::regex identifier(R"([a-z0-9][a-z0-9._-]{0,127})");
        if (!std::regex_match(network, identifier) || network == "custom" || BMKnownMasterFamily(network))
            return BMError("Enter a non-preset network identifier (letters, digits, dots, hyphens or underscores)");
        customMaster = field("master_address");
        customPort = field("master_port");

        if (const auto *error = BMClientValueError("MasterAddress", customMaster, {}))
            return BMError(std::string("Invalid MasterAddress: ") + error);
        if (const auto *error = BMClientValueError("MasterPort", customPort, {}))
            return BMError(std::string("Invalid MasterPort: ") + error);
    }

    // Explicit credentials for connections with their own master. Reject INI delimiters.
    std::string bridgePassword, callsign;
    if (ownMaster)
    {
        callsign = field("callsign");
        if (const auto *error = BMClientValueError("Callsign", callsign, {}))
            return BMError(std::string("Invalid Callsign: ") + error);
        if (!cmd.contains("bridge_password") || !cmd["bridge_password"].is_string())
            return BMError(custom ? "Enter the master password for this connection" :
                                    "Enter the AmComm password for this connection");
        bridgePassword = cmd["bridge_password"].get<std::string>();
        if (bridgePassword.empty() || bridgePassword.size() > 128 ||
            !std::all_of(bridgePassword.begin(), bridgePassword.end(), [](unsigned char c) {
                return c >= 33 && c <= 126 && c != '#' && c != ';';
            }))
            return BMError("Master password must be 1-128 printable ASCII characters without spaces, # or ;");
    }

    if (!BMValidName(name) && (create || !MmdvmClientInstance(name)))
        return BMError("Invalid client name");

    if (!std::regex_match(id, std::regex("[1-9][0-9]{6,8}")))
        return BMError("Invalid DMR ID");

    if (!std::regex_match(tg, std::regex("[1-9][0-9]{0,7}"))
        || std::stoul(tg) > 16777215)
        return BMError("Invalid talkgroup");

    if (module.size() != 1 ||
        module[0] < 'A' || module[0] > 'Z' ||
        !g_Reflector.IsValidModule(module[0]))
        return BMError("Invalid module");

    
    if (enabled && !g_Reflector.IsModuleOpenTo(
            module[0], EProtocol::mmdvmclient))
        return BMError(
            "Selected module does not permit MMDVMClient traffic");

    if (ts != 1 && ts != 2)
        return BMError("Invalid timeslot");

    const auto path = g_Reflector.GetConfigPath();

    std::string original;

    if (!BMReadFile(path, original))
        return BMError("Cannot read configuration");

    if (cmd.value("revision", std::string()) !=
        BMRevision(original))
        return BMError(
            "Configuration has changed. Refresh bridges "
            "before saving again.");

    CConfigure savedConfig;
    if (savedConfig.ReadData(path))
        return BMError("Unable to read saved configuration");
    const auto savedData = savedConfig.GetDataCopy();

    BMClientOverrides edits;
    if (!create && cmd.contains("settings"))
    {
        const auto &settings = cmd.at("settings");
        if (!settings.is_object() || settings.size() > BMClientEditorFields.size() + 2)
            return BMError("Client settings must be an object of supported INI fields");
        for (auto it = settings.begin(); it != settings.end(); ++it)
        {
            const auto &key = it.key();
            if (!BMClientEditorFields.count(key) && !BMIsSecret(key))
                return BMError("Unsupported client setting");
            if (!it.value().is_string())
                return BMError("Client setting " + key + " must be a string");
            const auto &value = it.value().get_ref<const std::string &>();
            if (BMIsSecret(key) && value.empty())
                continue;
            if (const auto *error = BMClientValueError(key, value, savedData))
                return BMError("Invalid " + key + ": " + error);
            edits.emplace(key, value);
        }
    }
    if (!create)
        return BMSaveExistingClient(path, original, savedData, name, id, "TG" + tg, module[0], ts, enabled, std::move(edits));

    constexpr char amcommMaster[] = "3103.amcomm.network";
    const auto createMaster = custom ? customMaster : requestedNetwork == "amcomm.network" ? std::string(amcommMaster) :
        MmdvmClientNetwork(savedData.value(MmdvmClientKeys(1).address, std::string()), "");
    if (BMMasterNetworkConflict(createMaster, network))
        return BMError("Network must match the known master domain for the new client");

    // Custom adds use a module without any enabled outbound MMDVM mapping.
    if (enabled)
    {
        const auto primaryKeys = MmdvmClientKeys(1);
        if (savedData.value(primaryKeys.rxfreq, 0U) > BMMaxWireFrequency)
            return BMEffectiveFrequencyError("RxFreq");
        if (savedData.value(primaryKeys.txfreq, 0U) > BMMaxWireFrequency)
            return BMEffectiveFrequencyError("TxFreq");

        const auto overlapNetwork = BMOverlapNetwork(createMaster, network);
        const auto conflict = BMNewAssignmentConflict(savedData, name, overlapNetwork, {module[0]});
        if (!conflict.empty())
            return BMError(conflict);
    }

    std::map<std::string, unsigned> clientSlots;
    std::set<unsigned> usedSlots{1};
    for (unsigned n = 2; n <= MMDVMCLI_MAX_INSTANCES; ++n)
    {
        const auto key = MmdvmClientNameKey(n);
        if (savedData.contains(key))
        {
            clientSlots[savedData.at(key).get<std::string>()] = n;
            usedSlots.insert(n);
        }
        else if (savedData.contains(MmdvmClientKeys(n).enable))
            usedSlots.insert(n);
    }
    unsigned newSlot = 0;
    for (unsigned n = 2; n <= MMDVMCLI_MAX_INSTANCES; ++n)
    {
        if (!usedSlots.count(n) && !g_Reflector.GetProtocols().IsMmdvmSlotRetired(n))
        {
            newSlot = n;
            break;
        }
    }
    if (!newSlot)
        return BMError("No available client slots; retired slots are reserved until restart");

    std::istringstream input(original);
    std::ostringstream output;
    std::string line, section;
    unsigned clients = 0;
    while (std::getline(input, line))
    {
        std::string nextSection;
        if (BMSectionName(line, nextSection))
        {
            section = nextSection;
            if (section == name)
                return BMError("Client already exists");
            if (BMValidName(section))
                ++clients;
            if (clientSlots.count(section))
            {
                output << line << "\n" << "Instance = " << clientSlots.at(section) << "\n";
                continue;
            }
        }
        if (clientSlots.count(section))
        {
            const auto eq = line.find('=');
            if (eq != std::string::npos && BMTrim(line.substr(0, eq)) == "Instance")
                continue;
        }
        output << line << "\n";
    }
    if (clients >= MMDVMCLI_MAX_INSTANCES)
        return BMError("Maximum clients reached");
    if (name == "MMDVMClient")
        return BMError("Primary client must already exist");
    output << "\n[" << name << "]\n"
           << "Instance = " << newSlot << "\n"
           << "Network = " << network << "\n";
    if (ownMaster)
    {
        output << "MasterAddress = " << createMaster << "\n"
               << "MasterPort = " << (custom ? customPort : "62031") << "\n"
               << "Callsign = " << callsign << "\n"
               << "Password = " << bridgePassword << "\n"
               << "BlockProtocols = MMDVMClient\n";
    }
    output << "Enable = " << (enabled ? "true" : "false") << "\n"
           << "DmrId = " << id << "\n"
           << "TG" << tg << " = " << module << ",TS" << ts << "\n";
    return BMCommitConfig(path, original, output.str());
}


static json BMClientSettings(json data, bool mappings)
{
    json result = json::object();

    for (auto it = data.begin(); it != data.end(); ++it)
    {
        const auto &key = it.key();

        if (key.compare(0, 8, "mmdvmcli") != 0)
            continue;

        if (!mappings &&
            std::regex_match(key,
                std::regex("mmdvmcli[0-9]*(TG[0-9]+|AdminDisabled)")))
            continue;

        result[key] = it.value();
    }

    return result;
}



bool BMRequiresRestart(
    const json &saved,
    const json &running)
{
    auto candidate = BMClientSettings(saved, false);
    auto current = BMClientSettings(running, false);

    unsigned lifecycleChanges = 0;

    auto eraseSlot = [](json &data, unsigned n)
    {
        const auto prefix = MmdvmClientPrefix(n);

        for (auto it = data.begin(); it != data.end();)
        {
            if (it.key().compare(
                    0, prefix.size(), prefix) == 0)
                it = data.erase(it);
            else
                ++it;
        }
    };

    for (unsigned n = 2;
         n <= MMDVMCLI_MAX_INSTANCES; ++n)
    {
        const auto ck = MmdvmClientKeys(n);
        const auto nameKey = MmdvmClientNameKey(n);

        const bool existsBefore =
            running.contains(nameKey) ||
            running.contains(ck.enable);

        const bool existsAfter =
            saved.contains(nameKey) ||
            saved.contains(ck.enable);

        // New named client.
        if (!existsBefore &&
            saved.contains(nameKey) &&
            saved.value(ck.enable, false))
        {
            if (g_Reflector.GetProtocols()
                    .IsMmdvmSlotRetired(n))
                return true;

            eraseSlot(candidate, n);
            ++lifecycleChanges;
        }

        // Removal of an existing named client.
        else if (existsBefore &&
                 !existsAfter &&
                 running.contains(nameKey))
        {
            eraseSlot(current, n);
            ++lifecycleChanges;
        }
    }

    if (lifecycleChanges > 1)
        return true;

    return candidate != current;
}

bool BMListenerAutolinkRequiresRestart(const json &saved, const json &running)
{
    for (const auto *key : {&g_Keys.ysf.autolinkmod, &g_Keys.p25.autolinkmod,
                            &g_Keys.nxdn.autolinkmod, &g_Keys.mmdvm.autolinkmod})
        if (saved.value(*key, std::string()) != running.value(*key, std::string()))
            return true;
    return false;
}

json BMConfigList()
{
    std::lock_guard<std::mutex> lock(bmConfigMutex);


    std::string content;

    if (!BMReadFile(g_Reflector.GetConfigPath(), content))
        return BMError("Cannot read saved configuration");

    static std::string cachedRevision;
    static json cachedData;
    static std::string cachedModules;

    const auto revision = BMRevision(content);

    if (cachedRevision != revision || cachedData.is_null())
    {
        CConfigure saved;

        if (saved.ReadData(g_Reflector.GetConfigPath()))
            return BMError("Unable to validate saved configuration");

        cachedData = saved.GetDataCopy();
        cachedModules = saved.GetString(g_Keys.modules.modules);
        cachedRevision = revision;
    }

    const auto data = cachedData;
    const auto running = g_Configure.GetDataCopy();
    const auto sections = BMReadClientSections(content);

    json clients = json::array();

    for (unsigned n = 1; n <= MMDVMCLI_MAX_INSTANCES; ++n)
    {
        const auto ck = MmdvmClientKeys(n);
        const auto nameKey = MmdvmClientNameKey(n);

        if (!data.contains(ck.enable) &&
            !data.contains(nameKey))
            continue;

        json client = {
            {"instance", n},
            {"name", data.value(
                nameKey, MmdvmClientDefaultName(n))},
            {"enabled", data.value(ck.enable, false)},
            {"dmrid", data.value(ck.dmrid, 0U)},
            {"master", data.value(ck.address, std::string())},
            {"network", MmdvmClientNetwork(
                data.value(ck.network, std::string()),
                data.value(ck.address, std::string()))},
            {"talkgroups", json::array()}
        };

        const auto name = client["name"].get<std::string>();
        // Prefill effective non-secret values. Saving writes only explicitly
        // submitted keys, not the other values inherited by this row.
        auto settings = json::object();
        for (const auto &field : BMClientEditorFields)
            settings[field.first] = BMResolvedField(sections, name, field.first, field.second);
        client["settings"] = std::move(settings);
        client["network_override"] = BMOverride(sections, name, "Network") != nullptr;
        client["master_override"] = BMOverride(sections, name, "MasterAddress") != nullptr;
        client["password_set"] = !BMResolvedField(sections, name, "Password", BMInheritance::Named).empty();
        auto apiKey = BMOverride(sections, name, "BrandMeisterApiKey");
        if (!apiKey && n > 1 && BMOverride(sections, "MMDVMClient", "MasterAddress") &&
            BMEffectiveNetwork(sections, "MMDVMClient") == BMEffectiveNetwork(sections, name))
            apiKey = BMOverride(sections, "MMDVMClient", "BrandMeisterApiKey");
        client["api_key_set"] = apiKey && !apiKey->empty();
        client["missing_settings"] = BMMissingClientSettings(sections, name);

        const auto prefix = MmdvmClientPrefix(n) + "TG";

        for (auto it = data.begin(); it != data.end(); ++it)
        {
            if (it.key().compare(0, prefix.size(), prefix) != 0)
                continue;

            const auto tg = it.key().substr(prefix.size());

            if (tg.empty() ||
                !std::all_of(tg.begin(), tg.end(),
                    [](unsigned char c) {
                        return std::isdigit(c);
                    }))
                continue;

            client["talkgroups"].push_back({
                {"tg", tg},
                {"mapping", it.value()}
            });
        }

        clients.push_back(client);
    }

    return {
        {"status", "ok"},
        {"clients", clients},
        {"modules", cachedModules},
        {"compatible_modules", [&]() {
            std::string modules;

            for (char m : g_Reflector.GetModules())
            {
                if (g_Reflector.IsModuleOpenTo(
                        m, EProtocol::mmdvmclient))
                    modules += m;
            }

            return modules;
        }()},

        
{"pending",
    BMClientSettings(data, true) !=
    BMClientSettings(running, true)},
{"restart_required",
    BMRequiresRestart(data, running)}
,
        {"listener_autolink_restart_required", BMListenerAutolinkRequiresRestart(data, running)},
        {"revision", BMRevision(content)}
    };
}


json BMConfigRemove(const json &cmd)
{
    std::lock_guard<std::mutex> lock(bmConfigMutex);

    const auto name = cmd.value("name", std::string());
    const bool prepare = cmd.value("prepare", false);

    if (!BMValidName(name) || name == "MMDVMClient")
        return BMError("The primary client cannot be deleted");

    const auto path = g_Reflector.GetConfigPath();
    std::string original;

    if (!BMReadFile(path, original))
        return BMError("Cannot read configuration");

    if (cmd.value("revision", std::string()) !=
        BMRevision(original))
        return BMError("Configuration changed. Refresh first.");

    CConfigure saved;

    if (saved.ReadData(path))
        return BMError("Saved configuration is invalid");

    if (BMClientSettings(saved.GetDataCopy(), false) !=
        BMClientSettings(g_Configure.GetDataCopy(), false))
        return BMError("Apply pending client changes first");

    // Copy API settings while holding the protocol lock.
    // Never perform HTTP requests under that lock.
    CBrandMeisterApi api;
    std::string network;

    bool found = false;
    bool hasMappings = false;
    bool hasDynamic = false;

    {
        auto &protocols = g_Reflector.GetProtocols();

        struct Guard {
            CProtocols &p;
            explicit Guard(CProtocols &v) : p(v) { p.Lock(); }
            ~Guard() { p.Unlock(); }
        } guard(protocols);

        for (const auto &client : protocols.MmdvmClients())
        {
            if (client->GetName() != name)
                continue;

            found = true;
            api = client->GetBmApi();
            network = client->GetNetwork();

            for (const auto &m :
                 client->GetTGMap().GetAllMappings())
            {
                hasMappings = true;

                if (!m.is_static)
                    hasDynamic = true;
            }

            break;
        }
    }

    if (!found)
        return BMError("Client must be running for safe deletion");

    const bool isAmComm = network == "amcomm.network";

    if (!isAmComm && network != "brandmeister.network")
        return BMError("Unsupported network for deletion");

    if (!isAmComm && !api.IsConfigured())
        return BMError("BrandMeister API is not configured");

    if (hasDynamic)
        return BMError("Remove dynamic talkgroups first");

    std::istringstream input(original);
    std::ostringstream output;

    std::string line;
    bool inside = false;
    bool sectionFound = false;
    unsigned removedMappings = 0;

    while (std::getline(input, line))
    {
        std::string section;

        if (BMSectionName(line, section))
        {
            inside = section == name;

            if (inside)
            {
                if (sectionFound)
                    return BMError("Duplicate client section");

                sectionFound = true;

                if (!prepare)
                    continue;
            }
        }

        if (inside)
        {
            auto text = BMTrim(line);
            auto eq = text.find('=');

            if (eq != std::string::npos)
            {
                auto key = BMTrim(text.substr(0, eq));

                if (key == "TS1" || key == "TS2" ||
                    std::regex_match(
                        key, std::regex("TG[0-9]+")))
                {
                    ++removedMappings;
                    continue;
                }
            }

            if (!prepare)
                continue;
        }

        output << line << "\n";
    }

    if (!sectionFound)
        return BMError("Client configuration not found");

    if (prepare)
    {
        auto result = BMCommitConfig(
            path, original, output.str());

        if (result.value("status", std::string()) == "ok")
            result["message"] =
                "Deletion prepared. Reload configuration "
                "and verify BrandMeister synchronization "
                "before confirming deletion.";

        return result;
    }

    if (removedMappings || hasMappings)
        return BMError(
            "Prepare deletion and reload configuration first");

    
    if (!isAmComm)
    {
        std::vector<BMTalkgroup> subscriptions;

        if (!api.GetStaticTGs(subscriptions))
            return BMError(
                "Unable to verify BrandMeister subscriptions");

        if (!subscriptions.empty())
            return BMError(
                "BrandMeister still has static subscriptions");
    }

    auto result = BMCommitConfig(
        path, original, output.str());

    if (result.value("status", std::string()) == "ok")
        result["message"] =
            "Client removed from saved configuration. "
            "Reload configuration to complete live deletion.";

    return result;
}


// Read-only configuration inventory. Never serialize raw INI or arbitrary keys.
static std::string BMGeneralPolicy(const std::string &, const std::string &);

enum class BMPrivateRead { missing, unsafe, ok };

static BMPrivateRead BMReadPrivateFile(const std::string &path, std::string &bytes)
{
    constexpr size_t limit = 65536;
    const int fd = open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) return errno == ENOENT ? BMPrivateRead::missing : BMPrivateRead::unsafe;
    struct ReadFD { int fd; ~ReadFD() { close(fd); } } reader{fd};
    struct stat st {};
    if (fstat(fd,&st) || !S_ISREG(st.st_mode) || st.st_uid != 0 || st.st_nlink != 1 ||
        (st.st_mode & 0077) || st.st_size > static_cast<off_t>(limit)) return BMPrivateRead::unsafe;
    bytes.clear();
    char buffer[4096];
    while (true)
    {
        const auto n = read(fd,buffer,sizeof(buffer));
        if (n == 0) return BMPrivateRead::ok;
        if (n < 0 && errno == EINTR) continue;
        if (n < 0 || bytes.size() + static_cast<size_t>(n) > limit) return BMPrivateRead::unsafe;
        bytes.append(buffer,static_cast<size_t>(n));
    }
}

static bool BMIsModuleDescription(const std::string &section, const std::string &key)
{
    return section == "Modules" && key.size() == 12 && key.compare(0,11,"Description") == 0 &&
        key.back() >= 'A' && key.back() <= 'Z';
}

// Mirror CConfigure's header recognition without trimming the section name.
static bool BMGeneralSectionName(const std::string &text, std::string &section)
{
    if (text.size() < 3 || text.front() != '[') return false;
    const auto end = text.find(']');
    section = text.substr(1, end == std::string::npos ? end : end - 1);
    return true;
}

static json BMRunningModuleProtocols()
{
    json result=json::object();
    for (char m='A'; m<='Z'; ++m) {
        if (!g_Reflector.IsValidModule(m)) continue;
        json names=json::array();
        for (const auto &entry : ProtocolNames())
            if (g_Reflector.IsModuleOpenTo(m,entry.second)) names.push_back(entry.first);
        result[std::string(1,m)]=names;
    }
    return result;
}

static bool BMIsOptionalAutolinkListener(const std::string &section)
{
    return section == "P25" || section == "NXDN" || section == "MMDVM";
}

static bool BMIsListenerAutolink(const std::string &section, const std::string &key)
{
    return key == "AutoLinkModule" && (section == "YSF" || BMIsOptionalAutolinkListener(section));
}

json BMGeneralConfigList()
{
    std::lock_guard<std::mutex> lock(bmConfigMutex);
    const auto path = g_Reflector.GetConfigPath();
    struct stat st {};
    if (lstat(path.c_str(), &st) != 0 || !S_ISREG(st.st_mode) ||
        st.st_uid != 0 || (st.st_mode & 0077) != 0 || st.st_size > 1048576)
        return BMError("Unsafe configuration file");
    std::string content;
    if (!BMReadFile(path, content)) return BMError("Cannot read configuration");
    const std::vector<std::pair<std::string, std::set<std::string>>> allowed = {
        {"Names", {"Callsign", "SysopEmail", "Country", "Sponsor"}},
        {"CallingHome", {"Enable", "Country", "Comment"}},
        {"IP Addresses", {"IPv4Binding", "IPv6Binding"}},
        {"Modules", {"Modules", "DescriptionA", "DescriptionB", "DescriptionC", "DescriptionD", "DescriptionE", "DescriptionF", "DescriptionG", "DescriptionH", "DescriptionI", "DescriptionJ", "DescriptionK", "DescriptionL", "DescriptionM", "DescriptionN", "DescriptionO", "DescriptionP", "DescriptionQ", "DescriptionR", "DescriptionS", "DescriptionT", "DescriptionU", "DescriptionV", "DescriptionW", "DescriptionX", "DescriptionY", "DescriptionZ", "ProtocolsA", "ProtocolsB", "ProtocolsC", "ProtocolsD", "ProtocolsE", "ProtocolsF", "ProtocolsG", "ProtocolsH", "ProtocolsI", "ProtocolsJ", "ProtocolsK", "ProtocolsL", "ProtocolsM", "ProtocolsN", "ProtocolsO", "ProtocolsP", "ProtocolsQ", "ProtocolsR", "ProtocolsS", "ProtocolsT", "ProtocolsU", "ProtocolsV", "ProtocolsW", "ProtocolsX", "ProtocolsY", "ProtocolsZ"}},
        {"Transcoder", {"Port", "BindingAddress", "Modules"}},
        {"Echo", {"Enable", "Module"}},
        {"DCS", {"Enable", "Port"}},
        {"DExtra", {"Enable", "Port"}},
        {"DPlus", {"Enable", "Port"}},
        {"G3", {"Enable"}},
        {"MMDVM", {"Enable", "Port", "RequireAuth", "DynamicTimeout", "AutoLinkModule"}},
        {"DMRPlus", {"Enable", "Port"}},
        {"M17", {"Enable", "Port", "Callsign"}},
        {"YSF", {"Enable", "Port", "AutoLinkModule", "EnableDGID", "DefaultTxFreq", "DefaultRxFreq", "RegistrationID", "RegistrationName", "RegistrationDescription"}},
        {"P25", {"Enable", "Port", "AutoLinkModule", "ReflectorID"}},
        {"NXDN", {"Enable", "Port", "AutoLinkModule", "ReflectorID"}},
        {"URF", {"Enable", "Port"}},
        {"XLXPeer", {"Enable", "Port"}},
        {"USRP", {"Enable", "Callsign", "IPAddress", "RxPort", "TxPort", "Module"}},
        {"SvxReflector", {"Enable", "Host", "Port", "Callsign"}},
        {"SVXServer", {"Enable", "Port"}},
        {"DCSClient", {"Enable"}},
        {"DExtraClient", {"Enable"}},
        {"DPlusClient", {"Enable"}},
        {"YSFClient", {"Enable"}},
        {"Admin", {"Enable", "Port", "BindingAddress"}},
        {"WebSocket", {"Enable", "Port"}},
        {"Dashboard", {"Admin"}},
        {"Credentials", {"Backend"}},
        {"DMR ID DB", {"Mode", "RefreshMin"}},
        {"NXDN ID DB", {"Mode", "RefreshMin"}},
        {"YSF TX/RX DB", {"Mode", "RefreshMin"}}
    };
    std::map<std::string, std::map<std::string, std::string>> values;
    for (const auto &group : allowed)
        if (BMIsOptionalAutolinkListener(group.first))
            values[group.first].emplace("AutoLinkModule", "");
    std::istringstream input(content);
    std::string line, section;
    while (std::getline(input, line))
    {
        auto text = BMTrim(line);
        if (text.empty() || text.front() == '#' || text.front() == ';') continue;
        if (BMGeneralSectionName(text,section))
        {
            if (BMIsListenerAutolink(section,"AutoLinkModule"))
                values[section].emplace("AutoLinkModule", "");
            continue;
        }
        auto eq = text.find('=');
        if (eq == std::string::npos) continue;
        auto key = BMTrim(text.substr(0, eq));
        auto group = std::find_if(allowed.begin(), allowed.end(),
            [&](const auto &g) { return g.first == section; });
        if (group == allowed.end() || !group->second.count(key)) continue;
        auto value = text.substr(eq + 1);
        auto comment = value.find('#');
        if (comment != std::string::npos) value.resize(comment);
        values[section][key] = BMTrim(value);
    }
    const auto runningDescriptions = g_Reflector.GetModuleDescriptions();
    for (auto it = runningDescriptions.begin(); it != runningDescriptions.end(); ++it)
        values["Modules"].emplace("Description" + it.key(), "Module " + it.key());
    json groups = json::array();
    for (const auto &group : allowed)
    {
        json settings = json::array();
        auto found = values.find(group.first);
        if (found != values.end())
            for (const auto &entry : found->second)
            {
                if (BMIsModuleDescription(group.first,entry.first) &&
                    !g_Reflector.IsValidModule(entry.first.back())) continue;
                settings.push_back({{"key", entry.first}, {"value", entry.second}, {"policy",BMGeneralPolicy(group.first,entry.first)}});
            }
        if (!settings.empty()) groups.push_back({{"section", group.first}, {"settings", settings}});
    }
    std::string draftBytes;
    const auto draftRead = BMReadPrivateFile(path + ".general-draft.json",draftBytes);
    return {{"status", "ok"}, {"revision", BMRevision(content)},
            {"source", "saved"}, {"groups", groups},
            {"draft_exists",draftRead != BMPrivateRead::missing},
            {"draft_revision",draftRead == BMPrivateRead::ok ? BMRevision(draftBytes) : std::string()},
            {"running_dynamic_timeout",g_Configure.GetDataCopy().value(g_Keys.mmdvm.dynamictimeout,0U)},
            {"running_module_protocols",BMRunningModuleProtocols()},
            {"running_module_descriptions",runningDescriptions}};
}

// General configuration editing is deliberately allowlisted. Restart-only
// drafts never enter the active INI through this API. Listener startup
// modules can be saved directly, without requesting any reload or restart.
static std::string BMGeneralPolicy(const std::string &section, const std::string &key)
{
    if (BMIsListenerAutolink(section,key)) return "save_restart";
    if (section == "MMDVM" && key == "DynamicTimeout") return "live";
    if (section == "Names" && (key == "Sponsor" || key == "Country")) return "restart";
    if (section == "Modules" && key == "Modules") return "restart";
    if (section == "Modules" && std::regex_match(key, std::regex("Protocols[A-Z]"))) return "live";
    if (BMIsModuleDescription(section,key)) return "live";
    static const std::set<std::string> protocols = {"DCS", "DExtra", "DPlus", "G3", "MMDVM", "DMRPlus", "M17", "YSF", "P25", "NXDN", "URF", "XLXPeer"};
    if (protocols.count(section) && (key == "Enable" || (key == "Port" && section != "G3"))) return "restart";
    // Expanded settings are deliberately restart-only until activation coverage exists.
    static const std::map<std::string,std::set<std::string>> extra = {
        {"Names", {"Callsign", "SysopEmail"}},
        {"CallingHome", {"Enable", "Comment"}},
        {"IP Addresses", {"IPv4Binding", "IPv6Binding"}},
        {"Transcoder", {"Port", "BindingAddress", "Modules"}},
        {"Echo", {"Enable", "Module"}},
        {"M17", {"Callsign"}},
        {"MMDVM", {"RequireAuth"}},
        {"YSF", {"EnableDGID", "DefaultTxFreq", "DefaultRxFreq", "RegistrationID", "RegistrationName", "RegistrationDescription"}},
        {"P25", {"ReflectorID"}},
        {"NXDN", {"ReflectorID"}},
        {"USRP", {"Enable", "RxPort", "TxPort", "Module"}},
        {"SvxReflector", {"Enable", "Port"}}, {"SVXServer", {"Enable", "Port"}},
        {"DCSClient", {"Enable"}}, {"DExtraClient", {"Enable"}}, {"DPlusClient", {"Enable"}}, {"YSFClient", {"Enable"}},
        {"DMR ID DB", {"Mode", "RefreshMin"}}, {"NXDN ID DB", {"Mode", "RefreshMin"}}, {"YSF TX/RX DB", {"Mode", "RefreshMin"}}
    };
    const auto group=extra.find(section);
    if (group!=extra.end() && group->second.count(key)) return "restart";
    return "readonly";
}

static bool BMGeneralValue(const std::string &section, const std::string &key, const std::string &value)
{
    if (BMGeneralPolicy(section, key) == "readonly" || value.empty() || value.size() > 200 || BMTrim(value) != value) return false;
    for (unsigned char c : value) if (c < 32 || c == 127 || c == '#' || c == ';') return false;
    auto bounded = [&](unsigned long lo, unsigned long hi) {
        if (!std::regex_match(value,std::regex("[0-9]{1,10}"))) return false;
        const auto n=std::stoull(value); return n>=lo && n<=hi;
    };
    auto ip = [&](int family) { unsigned char bytes[16] {}; return inet_pton(family,value.c_str(),bytes)==1; };
    if (key=="IPv4Binding") return ip(AF_INET);
    if (key=="IPv6Binding") return ip(AF_INET6);
    if (section=="Transcoder" && key=="BindingAddress") return ip(AF_INET) || ip(AF_INET6);
    if (section=="Transcoder" && key=="Port") return bounded(0,40000);
    if (section=="Modules" && key=="Modules") {
        return std::regex_match(value,std::regex("[A-Z]{1,26}")) && std::set<char>(value.begin(),value.end()).size()==value.size();
    }
    if (section=="Transcoder" && key=="Modules") {
        if (value=="auto") return true;
        if (!std::regex_match(value,std::regex("[A-Z]{1,26}"))) return false;
        return std::set<char>(value.begin(),value.end()).size()==value.size();
    }
    if (section=="Names" && key=="Callsign") return std::regex_match(value,std::regex("URF[A-Z0-9]{3}"));
    if (section=="M17" && key=="Callsign") return std::regex_match(value,std::regex("M17-[A-Z0-9]{3}"));
    if (key=="SysopEmail") return std::regex_match(value,std::regex("[A-Za-z0-9_.+%-]+@[A-Za-z0-9.-]+\\.[A-Za-z]{2,63}"));
    if (key=="Comment") return value.size()<=100;
    if (key=="RequireAuth" || key=="EnableDGID") return value=="true" || value=="false";
    if (key=="Module" || key=="AutoLinkModule") return std::regex_match(value,std::regex("[A-Z]"));
    if (key=="RxPort" || key=="TxPort") return bounded(1024,65535);
    if (key=="DefaultTxFreq" || key=="DefaultRxFreq") return bounded(40000000,2600000000UL);
    if (key=="RegistrationID") return bounded(0,9999999);
    if (key=="RegistrationName") return value.size()<=13;
    if (key=="RegistrationDescription") return value.size()<=16;
    if (key=="ReflectorID") return bounded(0,section=="NXDN" ? 65535 : 16777215);
    if (key=="RefreshMin") return bounded(15,14400);
    if (key=="Mode") return value=="file" || value=="http" || value=="both";
    if (key == "Enable") return value == "true" || value == "false";
    if (key == "Port" || key == "DynamicTimeout")
    {
        if (!std::regex_match(value, std::regex("[0-9]{1,5}"))) return false;
        unsigned n = std::stoul(value);
        return key == "Port" ? n >= 1024 && n <= 65535 : n <= 1440;
    }
    if (key == "Country") return std::regex_match(value, std::regex("[A-Z]{2}"));
    if (key.compare(0, 9, "Protocols") == 0)
    {
        if (!std::regex_match(value, std::regex("[A-Za-z0-9_, -]+"))) return false;
        const auto names = SplitProtocolList(value);
        if (names.empty()) return false;
        for (const auto &name : names) if (!ProtocolNames().count(name)) return false;
        return true;
    }
    return true;
}

static json BMGeneralConfigEditLocked(const json &cmd)
{
    const auto path = g_Reflector.GetConfigPath();
    struct stat st {};
    if (lstat(path.c_str(), &st) || !S_ISREG(st.st_mode) || st.st_uid != 0 || (st.st_mode & 0077) || st.st_size > 1048576)
        return BMError("Unsafe configuration file");
    std::string original;
    if (!BMReadFile(path, original)) return BMError("Cannot read configuration");
    const auto revision = BMRevision(original);
    if (cmd.value("revision", std::string()) != revision) return BMError("Configuration changed. Refresh first.");
    const auto action = cmd.value("action", std::string());
    const auto draft = path + ".general-draft.json";
    if (action == "load")
    {
        std::string payload;
        if (BMReadPrivateFile(draft,payload) != BMPrivateRead::ok) return BMError("No safe draft available");
        auto saved = json::parse(payload, nullptr, false);
        if (!saved.is_object() || saved.value("revision",std::string()) != revision || !saved.contains("changes") || !saved["changes"].is_array() || saved["changes"].size() > 64) return BMError("Draft is stale or invalid; discard and recreate it");
        json changes = json::array();
        for (const auto &c : saved["changes"])
        {
            if (!c.is_object() || !c.contains("section") || !c.contains("key") || !c.contains("value") || !c["section"].is_string() || !c["key"].is_string() || !c["value"].is_string()) return BMError("Invalid draft");
            const auto section = c["section"].get<std::string>(), key = c["key"].get<std::string>(), value = c["value"].get<std::string>();
            if (!BMGeneralValue(section,key,value)) return BMError("Invalid draft setting");
            changes.push_back({{"section",section},{"key",key},{"value",value}});
        }
        return {{"status","ok"},{"changes",changes},{"message","Draft loaded; no active configuration change"}};
    }
    std::string expectedDraft;
    auto draftMatches = [&] {
        std::string bytes;
        const auto status = BMReadPrivateFile(draft,bytes);
        if (status == BMPrivateRead::missing) return expectedDraft.empty();
        return status == BMPrivateRead::ok && expectedDraft == BMRevision(bytes);
    };
    if (action == "stage" || action == "discard")
    {
        const auto token = cmd.find("draft_revision");
        if (token == cmd.end() || !token->is_string()) return BMError("Draft revision required. Refresh first.");
        expectedDraft = token->get<std::string>();
        if (!draftMatches()) return BMError("Draft changed or unavailable. Refresh first.");
    }
    if (action == "discard")
    {
        if (unlink(draft.c_str()) && errno != ENOENT) return BMError("Cannot discard draft");
        auto result = BMOk("Draft discarded; active INI unchanged");
        result["draft_revision"] = "";
        return result;
    }
    if (action != "validate" && action != "stage" && action != "apply") return BMError("Unsupported action");
    if (!cmd.contains("changes") || !cmd["changes"].is_array() || cmd["changes"].empty() || cmd["changes"].size() > 64)
        return BMError("Provide 1 to 64 changes");
    std::map<std::pair<std::string,std::string>, std::string> edits;
    bool restart = false;
    for (const auto &change : cmd["changes"])
    {
        if (!change.is_object() || !change.contains("section") || !change.contains("key") || !change.contains("value") || !change["section"].is_string() || !change["key"].is_string() || !change["value"].is_string()) return BMError("Invalid change");
        const auto section = change["section"].get<std::string>();
        const auto key = change["key"].get<std::string>();
        const auto value = change["value"].get<std::string>();
        if (!BMGeneralValue(section,key,value)) return BMError("Unsupported setting or invalid value");
        if (!edits.emplace(std::make_pair(section,key),value).second) return BMError("Duplicate change");
        if (BMIsModuleDescription(section,key) &&
            !g_Reflector.IsValidModule(key.back())) return BMError("Module is not active");
        if (section=="Modules" && key.compare(0,9,"Protocols")==0)
        {
            if (!g_Reflector.IsValidModule(key[9])) return BMError("Module is not active");
            bool permits=false;
            for (const auto &name : SplitProtocolList(value))
                if (ProtocolNames().at(name)==EProtocol::mmdvmclient) permits=true;
            if (!permits) {
                for (const auto &client : g_Reflector.GetProtocols().MmdvmClients())
                    if (client->GetTGMap().IsModuleInUse(key[9])) return BMError("Module has a DMR bridge mapping; remove it first");
            }
        }
        restart |= BMGeneralPolicy(section,key) == "restart";
    }
    const auto autolinks = std::count_if(edits.begin(), edits.end(), [](const auto &edit) {
        return BMIsListenerAutolink(edit.first.first,edit.first.second);
    });
    if (autolinks) {
        if (static_cast<size_t>(autolinks) != edits.size() || action == "stage")
            return BMError("Save listener autolinks separately; restart the reflector after saving");
        CConfigure saved;
        if (saved.ReadData(path)) return BMError("Cannot parse saved configuration");
        const auto modules = saved.GetString(g_Keys.modules.modules);
        for (const auto &edit : edits)
            if (modules.find(edit.second) == std::string::npos)
                return BMError("AutoLinkModule must be an enabled module");
    }
    // Module creation is restart-only. Removal is deliberately disabled until
    // all external mapping dependencies can be checked.
    std::string additions, removed;
    auto membership = edits.find({"Modules","Modules"});
    if (membership != edits.end()) {
        CConfigure saved;
        if (saved.ReadData(path)) return BMError("Cannot parse saved configuration");
        const auto active = saved.GetString(g_Keys.modules.modules);
        const auto &requested = membership->second;
        for (char m : active) if (requested.find(m)==std::string::npos) removed += m;
        if (!removed.empty()) {
            // Conservative dependency gate: raw settings protect even disabled links.
            auto references = [&](std::string value) {
                for (auto &c : value) c = char(std::toupper((unsigned char)c));
                return value.find_first_of(removed)!=std::string::npos;
            };
            auto data = saved.GetDataCopy();
            if (data != g_Configure.GetDataCopy()) return BMError("Resolve saved/running differences before removing modules");
            for (char m : removed) {
                if (saved.GetModuleTG(m)) return BMError("Module has a configured talkgroup; remove dependency first");
                if (g_Reflector.GetTCModules().find(m)!=std::string::npos || g_Reflector.GetEchoModule()==m)
                    return BMError("Module has a transcoder or echo assignment");
                for (const auto &client : g_Reflector.GetProtocols().MmdvmClients())
                    if (client->GetTGMap().IsModuleInUse(m)) return BMError("Module has a DMR bridge mapping");
                auto &protocols = g_Reflector.GetProtocols();
                struct RemovalGuard { CProtocols &p; explicit RemovalGuard(CProtocols &v):p(v){p.Lock();} ~RemovalGuard(){p.Unlock();} } guard(protocols);
                if (!g_Reflector.GetModuleMappings(m).empty()) return BMError("Module has running protocol mappings");
            }
            std::istringstream scan(original);
            std::string row, group;
            while (std::getline(scan,row)) {
                std::string header;
                if (BMSectionName(row,header)) {group=header; continue;}
                auto text=BMTrim(row); if(text.empty() || text.front()=='#' || text.front()==';') continue;
                auto eq=text.find('='); if(eq==std::string::npos) continue;
                auto key=BMTrim(text.substr(0,eq)); auto value=BMTrim(text.substr(eq+1));
                auto comment=value.find('#'); if(comment!=std::string::npos) value=BMTrim(value.substr(0,comment));
                if (group=="Plugins" && key=="Load" && !value.empty()) return BMError("Module removal requires plugin dependency review");
                if (group=="Modules") {
                    if (key=="HideUnlisted" && references(value)) return BMError("Module is referenced by HideUnlisted");
                    for(char m:removed) if(key==std::string("TG")+m) return BMError("Module has a configured talkgroup");
                    continue;
                }
                if (key=="Module" || key=="AutoLinkModule" || key=="Modules" || key=="TS1" || key=="TS2") {
                    if (key=="Modules" && (value=="auto" || value=="AUTO")) return BMError("Automatic module assignments require manual review");
                    if (references(value)) return BMError("Module dependency in ["+group+"] "+key);
                }
                if (std::regex_match(key,std::regex("TG[0-9]+")) && references(value.substr(0,value.find(','))))
                    return BMError("Module talkgroup dependency in ["+group+"]");
                if (std::regex_match(key,std::regex("Map[0-9]+")) && !value.empty())
                    return BMError("Protocol client mappings require manual review before removing modules");
            }
            for (const auto &key : {g_Keys.files.interlink,g_Keys.files.terminal}) {
                if (!saved.Contains(key)) continue;
                auto file=saved.GetString(key); if(file.empty()) continue;
                std::ifstream input(file); if(!input) return BMError("Cannot inspect external module dependency file");
                std::string line; while(std::getline(input,line)) {
                    auto text=BMTrim(line);
                    if(!text.empty() && text.front()!='#' && text.front()!=';') return BMError("External interlink or terminal mappings require manual review before removing modules");
                }
                if(input.bad()) return BMError("Cannot read external module dependency file");
            }
        }
        for (char m : requested) if (active.find(m)==std::string::npos) additions += m;
        if (additions.empty() && removed.empty()) return BMError("No module membership changes");
        if (!additions.empty() && !removed.empty()) return BMError("Stage additions and removals separately");
        if (edits.size()!=1) return BMError("Stage module membership separately from other changes");
    }
    // Preserve every unmodified byte, including comments and line endings.
    std::map<std::pair<std::string,std::string>, unsigned> seen;
    struct ListenerHeader { unsigned count = 0; size_t end = 0; std::string eol; bool newline = false; };
    std::map<std::string, ListenerHeader> listeners;
    std::map<size_t, std::string, std::greater<size_t>> insertions;
    std::string updated, section, moduleEol, newListenerSections;
    size_t moduleSections = 0, moduleHeaderEnd = std::string::npos;
    unsigned moduleMembershipKeys = 0;
    for (size_t pos = 0; pos < original.size();)
    {
        const auto nl = original.find('\n',pos);
        const auto end = nl == std::string::npos ? original.size() : nl+1;
        std::string line = original.substr(pos,end-pos);
        pos = end;
        const auto text = BMTrim(line);
        if (BMGeneralSectionName(text,section))
        {
            if (BMIsListenerAutolink(section,"AutoLinkModule"))
            {
                auto &header = listeners[section];
                ++header.count;
                header.end = updated.size() + line.size();
                header.newline = nl != std::string::npos;
                header.eol = line.size() > 1 && line[line.size()-2] == '\r' ? "\r\n" : "\n";
            }
            if (section == "Modules")
            {
                ++moduleSections;
                if (nl != std::string::npos && text.find(']') != std::string::npos)
                {
                    moduleHeaderEnd = updated.size() + line.size();
                    moduleEol = line.size() > 1 && line[line.size()-2] == '\r' ? "\r\n" : "\n";
                }
            }
        }
        else
        {
            const auto eq = line.find('=');
            if (!text.empty() && text.front() != '#' && text.front() != ';' && eq != std::string::npos)
            {
                auto id = std::make_pair(section,BMTrim(line.substr(0,eq)));
                if (id.first == "Modules" && id.second == "Modules") ++moduleMembershipKeys;
                auto edit = edits.find(id);
                if (edit != edits.end())
                {
                    ++seen[id];
                    size_t begin = eq+1;
                    while (begin < line.size() && line[begin]!='\r' && line[begin]!='\n' &&
                           std::isspace(static_cast<unsigned char>(line[begin]))) ++begin;
                    size_t finish = line.find('#',begin);
                    if (finish == std::string::npos) finish = line.size();
                    while (finish > begin && std::isspace(static_cast<unsigned char>(line[finish-1]))) --finish;
                    line.replace(begin,finish-begin,edit->second);
                }
            }
        }
        updated += line;
    }
    std::string missingDescriptions;
    for (const auto &edit : edits)
    {
        const auto count = seen[edit.first];
        if (BMIsModuleDescription(edit.first.first,edit.first.second))
        {
            if (moduleSections != 1 || moduleHeaderEnd == std::string::npos || moduleMembershipKeys != 1)
                return BMError("Ambiguous Modules section");
            if (count == 0)
            {
                missingDescriptions += edit.first.second + " = " + edit.second + moduleEol;
                continue;
            }
        }
        if (BMIsListenerAutolink(edit.first.first,edit.first.second))
        {
            const auto &listener = edit.first.first;
            const auto &header = listeners[listener];
            if (header.count == 0 && BMIsOptionalAutolinkListener(listener))
            {
                const std::string eol = original.find("\r\n") != std::string::npos ? "\r\n" : "\n";
                newListenerSections += eol + "[" + listener + "]" + eol + "Enable = false" + eol +
                    "AutoLinkModule = " + edit.second + eol;
                continue;
            }
            if (header.count != 1) return BMError("Missing or duplicate listener section");
            if (count == 0)
            {
                insertions[header.end] = (header.newline ? "" : header.eol) +
                    "AutoLinkModule = " + edit.second + header.eol;
                continue;
            }
        }
        if (count != 1) return BMError("Setting missing or duplicated; edit refused");
    }
    for (const auto &insertion : insertions) updated.insert(insertion.first,insertion.second);
    if (!newListenerSections.empty())
    {
        if (!updated.empty() && updated.back() != '\n')
            updated += newListenerSections.front() == '\r' ? "\r\n" : "\n";
        updated += newListenerSections;
    }
    if (!missingDescriptions.empty()) updated.insert(moduleHeaderEnd,missingDescriptions);
    if (!additions.empty()) {
        // Never activate dormant per-module settings implicitly. Reject any
        // existing module-specific definitions, including commented-in TG keys.
        std::istringstream scan(original);
        std::string row, group;
        size_t moduleSections=0;
        while (std::getline(scan,row)) {
            std::string header;
            if (BMSectionName(row,header)) {group=header; if(group=="Modules") ++moduleSections; continue;}
            if (group!="Modules") continue;
            auto text=BMTrim(row);
            if (text.empty() || text.front()=='#' || text.front()==';') continue;
            auto eq=text.find('='); if(eq==std::string::npos) continue;
            auto key=BMTrim(text.substr(0,eq));
            for(char m:additions) if(key==std::string("Description")+m || key==std::string("Protocols")+m || key==std::string("TG")+m)
                return BMError("New module has pre-existing settings; review manually");
        }
        if(moduleSections!=1) return BMError("Ambiguous Modules section");
        // Insert explicit defaults immediately after the single Modules header.
        size_t pos=0;
        while(pos<updated.size()) {
            auto nl=updated.find('\n',pos);
            auto end=nl==std::string::npos?updated.size():nl+1;
            std::string header;
            if(BMSectionName(updated.substr(pos,end-pos),header) && header=="Modules") {
                std::string extra;
                if(nl==std::string::npos) extra="\n";
                for(char m:additions) extra += std::string("Description")+m+" = Module "+m+"\nProtocols"+m+" = M17\n";
                updated.insert(end,extra);break;
            }
            pos=end;
        }
    }
    if (!removed.empty()) {
        std::string kept, group;
        size_t moduleSections=0;
        for(size_t pos=0;pos<updated.size();) {
            auto nl=updated.find('\n',pos); auto end=nl==std::string::npos?updated.size():nl+1;
            auto row=updated.substr(pos,end-pos); pos=end;
            std::string header;
            if(BMSectionName(row,header)) {group=header; if(group=="Modules") ++moduleSections; kept+=row; continue;}
            auto text=BMTrim(row); auto eq=text.find('='); bool drop=false;
            if(group=="Modules" && !text.empty() && text.front()!='#' && text.front()!=';' && eq!=std::string::npos) {
                auto key=BMTrim(text.substr(0,eq));
                for(char m:removed) if(key==std::string("Description")+m || key==std::string("Protocols")+m) drop=true;
            }
            if(!drop) kept+=row;
        }
        if(moduleSections!=1) return BMError("Ambiguous Modules section");
        updated.swap(kept);
    }

    if (updated == original) return BMError("No changes to apply");
    json preview=json::array();
    for (const auto &edit : edits) preview.push_back({{"section",edit.first.first},{"key",edit.first.second},{"value",edit.second}});
    if (action == "apply")
    {
        // Restart-required settings are written to the active INI (validated,
        // backed up, ownership/mode preserved) but never signalled: the running
        // daemon keeps its current settings until the operator restarts it.
        if (autolinks || restart)
        {
            auto result = BMCommitConfig(path,original,updated,BMCommitMode::listenerAutolink);
            if (result.value("status",std::string()) != "ok")
            {
                if (result.value("durability_uncertain",false)) result["revision"] = BMRevision(updated);
                return result;
            }
            if (original != updated)
                result["message"] = autolinks ?
                    "Saved and backed up. Restart the reflector to apply listener autolinks." :
                    "Saved and backed up. Restart the reflector to apply these settings; running settings did not change.";
            result["revision"] = BMRevision(updated);
            result["restart_required"] = true;
            result["changes"] = preview;
            return result;
        }
        // Fail closed if any other saved configuration differs from the running snapshot.
        CConfigure saved;
        if (saved.ReadData(path)) return BMError("Cannot parse saved configuration");
        auto disk = saved.GetDataCopy();
        auto running = g_Configure.GetDataCopy();
        if (disk != running) return BMError("Saved settings are waiting for a reflector restart. Restart the reflector before making live changes.");
        const bool namesOnly = std::all_of(edits.begin(), edits.end(), [](const auto &edit) {
            return BMIsModuleDescription(edit.first.first, edit.first.second);
        });
        if (namesOnly)
            for (const auto &edit : edits)
                running[g_Keys.modules.descriptor[edit.first.second.back() - 'A']] = edit.second;
        auto result = BMCommitConfig(path,original,updated);
        if (result.value("status",std::string()) != "ok") return result;
        if (namesOnly)
        {
            // Serialized with SIGHUP by BMConfigMutex. Publish only after the
            // validated, revision-checked write succeeds; do not run reload hooks.
            g_Configure.SetData(std::move(running));
            return {{"status","ok"},{"message","Module names saved and applied"},{"revision",BMRevision(updated)},{"restart_required",false},{"changes",preview}};
        }
        if (kill(getpid(),SIGHUP) != 0) return BMError("Saved and backed up, but reload signal failed");
        return {{"status","ok"},{"message","Saved and backed up; reload requested"},{"revision",BMRevision(updated)},{"restart_required",false},{"changes",preview}};
    }
    const auto temp = path + ".general-check." + std::to_string(getpid()) + "." + std::to_string(std::chrono::system_clock::now().time_since_epoch().count());
    if (!BMWriteFile(temp,updated)) return BMError("Cannot create validation candidate");
    const bool valid = BMValidateFile(temp);
    unlink(temp.c_str());
    if (!valid) return BMError("Configuration validation failed; active INI unchanged");
    std::string current;
    if (!BMReadFile(path,current) || current != original) return BMError("Configuration changed during validation");
    const auto candidateRevision = BMRevision(updated);
    json result={{"status","ok"},{"restart_required",restart || autolinks != 0},{"revision",revision},
        {"candidate_revision",candidateRevision},{"changes",preview},
        {"message",action == "stage" ? "Draft saved separately; active INI unchanged" : "Candidate validated; active INI unchanged"}};
    if (action == "stage")
    {
        // Store only the allowlisted patch, never a copy of the secret-bearing INI.
        json draftData={{"revision",revision},{"changes",preview},{"restart_required",restart}};
        if (membership != edits.end()) draftData["candidate_revision"]=candidateRevision;
        const auto payload = draftData.dump(2) + "\n";
        result["draft_revision"] = BMRevision(payload);
        if (!BMWriteFile(temp,payload)) return BMError("Cannot write draft");
        if (!draftMatches()) { unlink(temp.c_str()); return BMError("Draft changed or unavailable. Refresh first."); }
        if (rename(temp.c_str(),draft.c_str())) { unlink(temp.c_str()); return BMError("Cannot publish draft"); }
    }
    return result;
}

json BMGeneralConfigEdit(const json &cmd)
{
    std::lock_guard<std::mutex> lock(bmConfigMutex);
    return BMGeneralConfigEditLocked(cmd);
}

// Only expose metadata and allowlisted editable values from private backups.
json BMGeneralBackups(const json &cmd)
{
    std::lock_guard<std::mutex> lock(bmConfigMutex);
    const auto path = g_Reflector.GetConfigPath();
    const fs::path active(path);
    const auto dir = active.has_parent_path() ? active.parent_path() : fs::path(".");
    const auto prefix = active.filename().string() + ".backup.";
    auto valid = [&](const fs::path &p) {
        const auto name = p.filename().string();
        struct stat st {};
        return name.compare(0,prefix.size(),prefix)==0 &&
            std::regex_match(name.substr(prefix.size()),std::regex("[0-9]+\\.[0-9]+")) &&
            !lstat(p.c_str(),&st) && S_ISREG(st.st_mode) && st.st_uid==0 &&
            !(st.st_mode & 0077) && st.st_size <= 1048576;
    };
    const auto action = cmd.value("action",std::string("list"));
    if (action == "list")
    {
        std::vector<std::pair<long long,std::string>> files;
        for (const auto &entry : fs::directory_iterator(dir))
        {
            if (!valid(entry.path())) continue;
            struct stat st {};
            if (lstat(entry.path().c_str(),&st)) continue;
            files.emplace_back(static_cast<long long>(st.st_mtime),entry.path().filename().string());
        }
        std::sort(files.rbegin(),files.rend());
        json backups=json::array();
        for (const auto &f : files) {
            if (backups.size()>=50) break;
            backups.push_back({{"id",f.second},{"timestamp",f.first}});
        }
        return {{"status","ok"},{"backups",backups}};
    }
    if (action != "preview") return BMError("Unsupported backup action");
    const auto id=cmd.contains("backup_id") && cmd["backup_id"].is_string() ? cmd["backup_id"].get<std::string>() : (cmd.contains("id") && cmd["id"].is_string() ? cmd["id"].get<std::string>() : std::string());
    if (id.empty() || id != fs::path(id).filename().string() || !valid(dir/id)) return BMError("Invalid backup");
    std::string current, previous;
    if (!BMReadFile(path,current) || !BMReadFile((dir/id).string(),previous)) return BMError("Cannot read configuration");
    if (cmd.value("revision",std::string()) != BMRevision(current)) return BMError("Configuration changed. Refresh first.");
    using Key=std::pair<std::string,std::string>;
    auto extract=[](const std::string &text) {
        std::map<Key,std::vector<std::string>> out;
        std::istringstream in(text); std::string line,section;
        while (std::getline(in,line)) {
            std::string header;
            if (BMSectionName(line,header)) {section=header;continue;}
            auto row=BMTrim(line); if (row.empty() || row.front()=='#' || row.front()==';') continue;
            auto eq=row.find('='); if (eq==std::string::npos) continue;
            auto key=BMTrim(row.substr(0,eq));
            if (BMGeneralPolicy(section,key)=="readonly") continue;
            auto value=row.substr(eq+1); auto comment=value.find('#');
            if (comment!=std::string::npos) value.resize(comment);
            out[{section,key}].push_back(BMTrim(value));
        }
        return out;
    };
    const auto now=extract(current), then=extract(previous);
    json changes=json::array();
    bool restart=false;
    unsigned skipped=0;
    for (const auto &v : then) {
        auto it=now.find(v.first);
        if (it==now.end() || it->second.size()!=1 || v.second.size()!=1) {++skipped;continue;}
        if (it->second.front()==v.second.front()) continue;
        const auto &section=v.first.first, &key=v.first.second, &value=v.second.front();
        if (!BMGeneralValue(section,key,value) || !BMGeneralValue(section,key,it->second.front()) || changes.size()>=64) {++skipped;continue;}
        restart |= BMGeneralPolicy(section,key)!="live";
        changes.push_back({{"section",section},{"key",key},{"value",value},{"current",it->second.front()}});
    }
    return {{"status","ok"},{"changes",changes},{"restart_required",restart},{"skipped",skipped},
        {"revision",BMRevision(current)},{"message","Selective restore preview only; credentials, bridge settings and unsupported fields are never restored here"}};
}

// Native request bridge. No service restart or shell command from the daemon.
json BMGeneralActivation(const json &cmd)
{
    std::lock_guard<std::mutex> lock(bmConfigMutex);
    const auto path = g_Reflector.GetConfigPath();
    // Native distribution remains default-off: both root-owned policy and marker are required.
    if (path != "/usr/local/etc/urfd-ng/urfd.ini")
        return BMError("Activation supervisor is not enabled for this configuration");
    auto readPrivate = [](const std::string &p, std::string &out) {
        struct stat st {};
        return !lstat(p.c_str(),&st) && S_ISREG(st.st_mode) && st.st_uid==0 && st.st_nlink==1 && !(st.st_mode & 0077) && st.st_size<=65536 && BMReadFile(p,out);
    };
    std::string marker, policyRaw;
    if (!readPrivate(path+".activation-enabled",marker) || marker!="production-v1\n")
        return BMError("Activation supervisor is not enabled");
    if (!readPrivate("/var/lib/urf-config-supervisor/health-policy.json",policyRaw))
        return BMError("Activation policy unavailable");
    const auto policy=json::parse(policyRaw,nullptr,false);
    if (!policy.is_object() || !policy.contains("activation_allowed") ||
        !policy["activation_allowed"].is_boolean() || !policy["activation_allowed"].get<bool>())
        return BMError("Activation policy disabled");
    const auto action=cmd.value("action",std::string());
    const auto queue=path+".activation-request.json";
    const auto history=path+".activation-history.json";
    if (action=="status") {
        std::string raw;
        json h=json::array();
        if (readPrivate(history,raw)) { h=json::parse(raw,nullptr,false); if (!h.is_array()) return BMError("Invalid activation history"); }
        struct stat st {};
        return {{"status","ok"},{"queued",lstat(queue.c_str(),&st)==0},{"history",h}};
    }
    if (action!="review" && action!="activate") return BMError("Unsupported activation action");
    std::string original,raw;
    if (!BMReadFile(path,original) || BMReadPrivateFile(path+".general-draft.json",raw) != BMPrivateRead::ok) return BMError("No safe draft available");
    const auto revision=BMRevision(original), draftRevision=BMRevision(raw);
    auto d=json::parse(raw,nullptr,false);
    if (!d.is_object() || d.value("revision",std::string())!=revision || !d.value("restart_required",false) || !d.contains("changes") || !d["changes"].is_array() || d["changes"].empty() || d["changes"].size()>12)
        return BMError("Draft stale or unsupported for production activation");
    const std::set<std::string> ports={"M17","YSF","P25","NXDN","URF","DCS","DExtra","DPlus","DMRPlus","MMDVM"};
    std::set<std::pair<std::string,std::string>> seen;
    for (const auto &c:d["changes"]) {
        if (!c.is_object() || !c.contains("section") || !c.contains("key") || !c.contains("value") || !c["section"].is_string() || !c["key"].is_string() || !c["value"].is_string()) return BMError("Invalid activation change");
        const auto section=c["section"].get<std::string>(), key=c["key"].get<std::string>(), value=c["value"].get<std::string>();
        const bool allowed=(section=="M17" && key=="Port") || (section=="Modules" && key=="Modules" && d["changes"].size()==1);
        if (!allowed || BMGeneralPolicy(section,key)!="restart" || !BMGeneralValue(section,key,value) || !seen.emplace(section,key).second) return BMError("Unsupported activation setting");
    }
    if (seen.count({"Modules","Modules"})) {
        auto checked=BMGeneralConfigEditLocked(json{{"action","validate"},{"revision",revision},{"changes",d["changes"]}});
        if (checked.value("status",std::string())!="ok") return checked;
        if (!d.contains("candidate_revision") || !d["candidate_revision"].is_string() || d["candidate_revision"]!=checked["candidate_revision"])
            return BMError("Module candidate changed; stage a new draft");
    }
    if (action=="review") return {{"status","ok"},{"revision",revision},{"draft_revision",draftRevision},{"changes",d["changes"]}};
    if (cmd.value("confirmation",std::string())!="RESTART" || cmd.value("revision",std::string())!=revision || cmd.value("draft_revision",std::string())!=draftRevision)
        return BMError("Review and explicitly confirm the current draft first");
    if (!BMWriteFile(queue,json({{"revision",revision},{"draft_revision",draftRevision}}).dump()+"\n")) return BMError("Activation already queued or unavailable");
    return BMOk("Activation queued; wait for supervisor status. This is not a restart confirmation.");
}
