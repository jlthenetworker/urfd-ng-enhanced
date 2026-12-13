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
                        const std::string &content)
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


static json BMCommitConfig(
    const std::string &path,
    const std::string &original,
    const std::string &updated)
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

    if (!BMWriteFile(temp, updated))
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

    if (rename(temp.c_str(), path.c_str()) != 0)
    {
        unlink(temp.c_str());
        return BMError("Unable to replace configuration");
    }

    int dirfd = open(
        fs::path(path).parent_path().c_str(),
        O_RDONLY | O_DIRECTORY);

    if (dirfd >= 0)
    {
        fsync(dirfd);
        close(dirfd);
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

    return BMCommitConfig(path, original, output.str());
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

    const auto requestedNetwork =
        cmd.value("network", std::string("brandmeister.network"));

    if (requestedNetwork != "brandmeister.network" &&
        requestedNetwork != "amcomm.network")
        return BMError("Unsupported DMR network");

    // Do not ship a fixed network credential. Require an operator-supplied
    // password for newly created AmComm connections. Reject INI delimiters.
    std::string bridgePassword;
    if (create && requestedNetwork == "amcomm.network")
    {
        if (!cmd.contains("bridge_password") || !cmd["bridge_password"].is_string())
            return BMError("Enter the AmComm password for this connection");
        bridgePassword = cmd["bridge_password"].get<std::string>();
        if (bridgePassword.empty() || bridgePassword.size() > 128 ||
            !std::all_of(bridgePassword.begin(), bridgePassword.end(), [](unsigned char c) {
                return c >= 33 && c <= 126 && c != '#' && c != ';';
            }))
            return BMError("AmComm password must be 1-128 printable ASCII characters without spaces, # or ;");
    }

    if (!BMValidName(name))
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

    std::string effectiveNetwork = requestedNetwork;

    // Existing clients retain their configured network.
    if (!create)
    {
        for (unsigned n = 1;
             n <= MMDVMCLI_MAX_INSTANCES; ++n)
        {
            const auto ck = MmdvmClientKeys(n);

            const auto clientName = savedData.value(
                MmdvmClientNameKey(n),
                MmdvmClientDefaultName(n));

            if (clientName != name)
                continue;

            effectiveNetwork = MmdvmClientNetwork(
                savedData.value(ck.network, std::string()),
                savedData.value(ck.address, std::string()));

            break;
        }
    }

    // Keep BrandMeister and AmComm on separate modules.
    if (enabled)
    {
        for (unsigned n = 1;
             n <= MMDVMCLI_MAX_INSTANCES; ++n)
        {
            const auto ck = MmdvmClientKeys(n);

            if (!savedData.value(ck.enable, false))
                continue;

            const auto clientName = savedData.value(
                MmdvmClientNameKey(n),
                MmdvmClientDefaultName(n));

            if (clientName == name)
                continue;

            const auto otherNetwork = MmdvmClientNetwork(
                savedData.value(ck.network, std::string()),
                savedData.value(ck.address, std::string()));

            const bool conflict =
                (effectiveNetwork == "brandmeister.network" &&
                 otherNetwork == "amcomm.network") ||
                (effectiveNetwork == "amcomm.network" &&
                 otherNetwork == "brandmeister.network");

            if (!conflict)
                continue;

            const auto prefix =
                MmdvmClientPrefix(n) + "TG";

            for (auto it = savedData.begin();
                 it != savedData.end(); ++it)
            {
                if (it.key().compare(
                        0, prefix.size(), prefix) != 0)
                    continue;

                if (!it.value().is_string())
                    continue;

                const auto mapping =
                    it.value().get<std::string>();

                if (!mapping.empty() &&
                    mapping[0] == module[0])
                    return BMError(
                        "Cross-network module conflict: Module " +
                        module + " is already assigned to " +
                        otherNetwork);
            }
        }
    }

// Protect clients with multiple static mappings.
    if (!create)
    {
        std::istringstream check(original);
        std::string row, currentSection;
        unsigned mappingCount = 0;

        while (std::getline(check, row))
        {
            std::string header;

            if (BMSectionName(row, header))
            {
                currentSection = header;
                continue;
            }

            if (currentSection != name)
                continue;

            auto text = BMTrim(row);
            auto eq = text.find('=');

            if (eq == std::string::npos)
                continue;

            auto key = BMTrim(text.substr(0, eq));

            if (key == "TS1" || key == "TS2")
                return BMError(
                    "Client uses advanced timeslot mappings. "
                    "Editing is not supported yet");

            if (std::regex_match(
                    key, std::regex("TG[0-9]+")))
                ++mappingCount;
        }

        if (mappingCount > 1)
            return BMError(
                "Client has multiple static talkgroups. "
                "Editing is not supported yet");
    }

std::istringstream input(original);
    std::ostringstream output;

    std::string line, section;
    bool found = false;
    bool inside = false;
    unsigned clients = 0;

    std::map<std::string, unsigned> clientSlots;
    std::set<unsigned> usedSlots;

    usedSlots.insert(1);

    for (unsigned n = 2;
         n <= MMDVMCLI_MAX_INSTANCES; ++n)
    {
        const auto key = MmdvmClientNameKey(n);

        if (savedData.contains(key))
        {
            clientSlots[savedData.at(key)
                .get<std::string>()] = n;

            usedSlots.insert(n);
        }
        else if (savedData.contains(
                     MmdvmClientKeys(n).enable))
        {
            usedSlots.insert(n);
        }
    }

    unsigned newSlot = 0;

    if (create)
    {
        for (unsigned n = 2;
             n <= MMDVMCLI_MAX_INSTANCES; ++n)
        {
            if (!usedSlots.count(n) &&
                !g_Reflector.GetProtocols().IsMmdvmSlotRetired(n))
            {
                newSlot = n;
                break;
            }
        }

        if (!newSlot)
            return BMError("No available client slots; retired slots are reserved until restart");
    }



    auto writeSettings = [&]() {

        if (create)
        {
            output << "Instance = " << newSlot << "\n";
            output << "Network = "
                   << requestedNetwork << "\n";

            if (requestedNetwork == "amcomm.network")
            {
                output << "MasterAddress = 3103.amcomm.network\n";
                output << "MasterPort = 62031\n";
                output << "Password = " << bridgePassword << "\n";
                output << "BlockProtocols = MMDVMClient\n";
            }
        }


        output << "Enable = "
               << (enabled ? "true" : "false") << "\n";
        output << "DmrId = " << id << "\n";
        output << "TG" << tg << " = "
               << module << ",TS" << ts << "\n";
    };

    while (std::getline(input, line))
    {
        std::string nextSection;

        if (BMSectionName(line, nextSection))
        {
            inside = false;
            section = nextSection;

            if (clientSlots.count(section))
                output << line << "\n"
                       << "Instance = "
                       << clientSlots.at(section)
                       << "\n";



            if (BMValidName(section))
                ++clients;

            if (section == name)
            {
                if (found || create)
                    return BMError("Client already exists");

                found = true;
                inside = true;

                if (!clientSlots.count(section))
                    output << line << "\n";

                writeSettings();
                continue;
            }
        }

        
        if (clientSlots.count(section))
        {
            auto eq = line.find('=');

            if (eq != std::string::npos &&
                BMTrim(line.substr(0, eq)) == "Instance")
                continue;

            if (!nextSection.empty() && section != name)
                continue;
        }

if (inside)
        {
            auto text = BMTrim(line);
            auto eq = text.find('=');

            if (eq != std::string::npos)
            {
                auto key = BMTrim(text.substr(0, eq));

                if (key == "Enable" ||
                    key == "DmrId" ||
                    key == "TS1" ||
                    key == "TS2" ||
                    std::regex_match(
                        key, std::regex("TG[0-9]+")))
                    continue;
            }
        }

        output << line << "\n";
    }

    if (!found)
    {
        if (!create)
            return BMError("Client not found");

        if (clients >= MMDVMCLI_MAX_INSTANCES)
            return BMError("Maximum clients reached");

        if (name == "MMDVMClient")
            return BMError("Primary client must already exist");

        output << "\n[" << name << "]\n";
        writeSettings();
    }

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
            {"master", data.value(
                ck.address, std::string())},
            
{"network", MmdvmClientNetwork(
    data.value(ck.network, std::string()),
    data.value(ck.address, std::string()))},
{"talkgroups", json::array()}

        };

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
        {"MMDVM", {"Enable", "Port", "RequireAuth", "DynamicTimeout"}},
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
    std::istringstream input(content);
    std::string line, section;
    while (std::getline(input, line))
    {
        auto text = BMTrim(line);
        if (text.empty() || text.front() == '#' || text.front() == ';') continue;
        if (BMGeneralSectionName(text,section)) continue;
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
// changes never enter the active INI through this API.
static std::string BMGeneralPolicy(const std::string &section, const std::string &key)
{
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
        {"YSF", {"AutoLinkModule", "EnableDGID", "DefaultTxFreq", "DefaultRxFreq", "RegistrationID", "RegistrationName", "RegistrationDescription"}},
        {"P25", {"AutoLinkModule", "ReflectorID"}},
        {"NXDN", {"AutoLinkModule", "ReflectorID"}},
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
    std::string updated, section, moduleEol;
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
        if (count != 1) return BMError("Setting missing or duplicated; edit refused");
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
    if (action == "apply" && restart) return BMError("Restart-required changes must be staged separately");
    if (action == "apply")
    {
        // Fail closed if any other saved configuration differs from the running snapshot.
        CConfigure saved;
        if (saved.ReadData(path)) return BMError("Cannot parse saved configuration");
        auto disk = saved.GetDataCopy();
        auto running = g_Configure.GetDataCopy();
        if (disk != running) return BMError("Saved and running configuration differ; resolve pending changes before live apply");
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
    json result={{"status","ok"},{"restart_required",restart},{"revision",revision},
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
        restart |= BMGeneralPolicy(section,key)=="restart";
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
