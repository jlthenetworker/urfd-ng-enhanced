"""Offline editor checks; daemon/API integration is separate."""
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / 'source/reflector/BMConfigManager.cpp').read_text()
PUBLIC = {
    'MasterAddress', 'MasterPort', 'Network', 'LocalPort', 'Callsign', 'Latitude',
    'Longitude', 'Location', 'Description', 'URL', 'RxFreq', 'TxFreq', 'Software',
    'Firmware', 'FallbackDmrId', 'BlockProtocols',
}


def between(start, end):
    return SOURCE.split(start, 1)[1].split(end, 1)[0]


class MmdvmEditorContract(unittest.TestCase):
    def test_list_attaches_allowlisted_settings_and_only_secret_presence(self):
        list_body = between('json BMConfigList()', 'json BMConfigRemove(')
        for key in ('settings', 'password_set', 'api_key_set', 'missing_settings'):
            self.assertIn(f'"{key}"', list_body, f'bm_list row lacks {key}')
        table = between('BMClientEditorFields{', '};')
        self.assertEqual(set(re.findall(r'\{"([^\"]+)"', table)), PUBLIC)

    def test_list_reports_local_network_and_master_overrides_as_booleans(self):
        list_body = between('json BMConfigList()', 'json BMConfigRemove(')
        for response_key, ini_key in (('network_override', 'Network'), ('master_override', 'MasterAddress')):
            self.assertIn(f'client["{response_key}"] = BMOverride(sections, name, "{ini_key}") != nullptr;',
                          list_body)

    def test_save_reads_settings_only_for_existing_clients(self):
        save = between('json BMConfigSave(', 'static json BMClientSettings(')
        self.assertRegex(save, r'!create\s*&&\s*cmd\.contains\("settings"\)')
        self.assertIn('BMCommitConfig(path, original,', save)

    @unittest.skipUnless(shutil.which('g++'), 'offline editor checks require g++')
    def test_existing_save_policies_and_wire_field_limits(self):
        # Run the actual editor and writer against a captured commit boundary.
        # Only parsed-config JSON/storage stand-ins are needed; no daemon or sockets.
        source = r'''
#include <algorithm>
#include <arpa/inet.h>
#include <cassert>
#include <map>
#include <regex>
#include <set>
#include <sstream>
#include <mutex>
#include <tuple>
#include <type_traits>
#include <vector>
#include "MmdvmClientConfig.h"

struct json
{
    std::map<std::string, std::string> fields;
    std::string itemKey, text;
    std::vector<json> items, settings;
    template<class T> T value(const std::string &key, T fallback) const
    {
        const auto found = fields.find(key);
        if (found == fields.end()) return fallback;
        if constexpr (std::is_same_v<T, std::string>) return found->second;
        else return static_cast<T>(std::stoul(found->second));
    }
    bool contains(const std::string &key) const { return fields.count(key); }
    static json array() { return {}; }
    static json object() { return {}; }
    bool empty() const { return items.empty(); }
    bool is_object() const { return true; }
    size_t size() const { return items.size(); }
    void push_back(const std::string &value) { json item; item.text = value; items.push_back(item); }
    json at(const std::string &key) const
    {
        json item;
        if (key == "settings") item.items = settings;
        else item.text = fields.at(key);
        return item;
    }
    json operator[](const std::string &key) const { return at(key); }
    template<class T> T get() const { return text; }
    template<class T> T get_ref() const { return text; }
    bool is_string() const { return true; }
    struct Iterator
    {
        std::vector<json>::const_iterator pos;
        bool operator!=(const Iterator &other) const { return pos != other.pos; }
        void operator++() { ++pos; }
        const json &operator*() const { return *pos; }
        const std::string &key() const { return pos->itemKey; }
        const json &value() const { return *pos; }
    };
    Iterator begin() const { return {items.begin()}; }
    Iterator end() const { return {items.end()}; }
};

static const std::set<std::string> &ProtocolNames() { static const std::set<std::string> names; return names; }
static std::string committed, fixtureIni;
static json fixtureData;
static std::mutex bmConfigMutex;
enum class EProtocol { mmdvmclient };
static const struct
{
    std::string GetConfigPath() const { return "fixture"; }
    bool IsValidModule(char module) const { return module == 'A' || module == 'B'; }
    bool IsModuleOpenTo(char, EProtocol) const { return true; }
    const auto &GetProtocols() const { return *this; }
    bool IsMmdvmSlotRetired(unsigned) const { return false; }
} g_Reflector;
struct CConfigure
{
    bool ReadData(const std::string &) const { return false; }
    json GetDataCopy() const { return fixtureData; }
};
static bool BMReadFile(const std::string &, std::string &ini) { ini = fixtureIni; return true; }
static std::string BMRevision(const std::string &) { return "fixture-revision"; }
static json BMError(const std::string &message) { json result; result.text = message; return result; }
static json BMCommitConfig(const std::string &, const std::string &, const std::string &candidate)
{
    committed = candidate;
    return {};
}
''' + 'enum class BMInheritance' + between('enum class BMInheritance', 'json BMConfigSave(') + r'''
static bool BMValidName(const std::string &name) { return name == "MMDVMClient" || BMIsNamedClient(name); }
static bool BMSectionName(const std::string &line, std::string &name) { return BMClientIniHeader(line, name); }
static std::string BMTrim(const std::string &line) { return BMIniTrim(line); }
''' + 'json BMConfigSetDisabled(' + between('json BMConfigSetDisabled(', 'enum class BMInheritance') + \
    'json BMConfigSave(' + between('json BMConfigSave(', 'static json BMClientSettings(') + r'''
static const std::string primary = "MMDVMClient", named = "MMDVMClient.fixture";
static const std::string base = "[MMDVMClient]\nEnable = false\nCallsign = N0AAA\n"
    "MasterAddress = old.example.invalid\nMasterPort = 062031\n";
static const std::string sibling = "[MMDVMClient.fixture]\nEnable = false\n";

static json parseFixture(const std::string &ini, const std::string &target,
                         bool previouslyEnabled, bool otherEnabled)
{
    json data;
    const auto sections = BMReadClientSections(ini);
    data.fields[MmdvmClientKeys(1).enable] = (target == primary ? previouslyEnabled : otherEnabled) ? "1" : "0";
    if (sections.count(named))
    {
        data.fields[MmdvmClientNameKey(2)] = named;
        data.fields[MmdvmClientKeys(2).enable] = (target == named ? previouslyEnabled : otherEnabled) ? "1" : "0";
    }
    for (unsigned slot = 1; slot <= 2; ++slot)
    {
        const auto who = slot == 1 ? primary : named;
        const auto ck = MmdvmClientKeys(slot);
        for (const auto &[key, parsed, inheritance] :
             {std::tuple{"MasterPort", ck.port, BMInheritance::Named},
              std::tuple{"MasterAddress", ck.address, BMInheritance::Named},
              std::tuple{"Network", ck.network, BMInheritance::WithMaster},
              std::tuple{"RxFreq", ck.rxfreq, BMInheritance::None},
              std::tuple{"TxFreq", ck.txfreq, BMInheritance::None}})
        {
            const auto value = BMResolvedField(sections, who, key, inheritance);
            if (!value.empty()) data.fields[parsed] = value;
        }
    }
    std::istringstream input(ini);
    std::string line, section;
    while (std::getline(input, line))
    {
        if (BMClientIniHeader(line, section)) continue;
        const auto key = BMClientIniKey(line);
        if (BMIsTalkgroup(key))
        {
            json mapping;
            mapping.itemKey = MmdvmClientPrefix(section == primary ? 1 : 2) + key;
            mapping.text = BMClientIniValue(line);
            data.fields[mapping.itemKey] = mapping.text;
            data.items.push_back(mapping);
        }
    }
    return data;
}

static std::string save(const std::string &ini, const std::string &target, BMClientOverrides edits,
                        bool enabled = false, bool previouslyEnabled = false,
                        bool otherEnabled = false, char module = 'A')
{
    committed.clear();
    const auto data = parseFixture(ini, target, previouslyEnabled, otherEnabled);
    return BMSaveExistingClient("fixture", ini, data, target, "1234567", "TG123", module, 2,
                                enabled, std::move(edits)).text;
}

static std::string add(const std::string &ini, const std::string &network, char module,
                       const std::string &callsign = "N0BBB")
{
    committed.clear();
    fixtureIni = ini;
    fixtureData = parseFixture(ini, "MMDVMClient.new", false, true);
    json cmd;
    cmd.fields = {{"create", "1"}, {"name", "MMDVMClient.new"}, {"revision", "fixture-revision"},
                  {"dmrid", "1234568"}, {"tg", "456"}, {"module", std::string(1, module)},
                  {"network", network}, {"callsign", callsign}, {"bridge_password", "synthetic-entry"}};
    return BMConfigSave(cmd).text;
}

static void reject(const std::string &message, const std::string &field)
{
    assert(message.find(field) != std::string::npos);
    assert(message.find(".invalid") == std::string::npos && message.find("fixture-password") == std::string::npos &&
           message.find("replacement-fixture") == std::string::npos);
    assert(committed.empty());
}

int main(int argc, char **argv)
{
    assert(argc == 2);
    const std::string test = argv[1];
    if (test == "target")
    {
        assert(save(base, primary, {{"MasterAddress", "next.example.invalid"}}).empty());
        const auto saved = base + "Password = fixture-password\n";
        reject(save(saved, primary, {{"MasterAddress", "next.example.invalid"}}), "Password");
        reject(save(saved, primary, {{"MasterPort", "62032"}}), "Password");
        reject(save(saved + sibling, named, {{"MasterAddress", "next.example.invalid"}}), "Password");
        assert(save(saved, primary, {{"MasterAddress", "OLD.EXAMPLE.INVALID"}, {"MasterPort", "62031"}}).empty());
        assert(save(saved, primary, {{"MasterAddress", "next.example.invalid"}, {"Password", "explicit-entry"}}).empty());
        assert(committed.find("Password = explicit-entry\n") != std::string::npos);
    }
    else if (test == "dependents")
    {
        const auto saved = base + "Password = fixture-password\n";
        reject(save(saved + sibling, primary, {{"MasterAddress", "next.example.invalid"},
                                              {"Password", "explicit-entry"}}), "named client");
        reject(save(base + sibling + "Password = fixture-password\n", primary,
                    {{"MasterAddress", "next.example.invalid"}}), "named client");
        reject(save(base + sibling + "Password = fixture-password\nMasterAddress = own.example.invalid\n", primary,
                    {{"MasterPort", "62032"}}), "named client");
        assert(save(saved + sibling + "MasterAddress = old.example.invalid\nMasterPort = 62031\n"
                    "Password = independently-configured\n", primary,
                    {{"MasterAddress", "next.example.invalid"}, {"MasterPort", "62032"},
                     {"Password", "explicit-entry"}}).empty());
        assert(save(saved + sibling, primary, {{"MasterAddress", "OLD.EXAMPLE.INVALID"}, {"MasterPort", "62031"}}).empty());
    }
    else if (test == "password-rotation")
    {
        const auto saved = base + "Password = fixture-password\n";
        const BMClientOverrides rotate{{"Password", "replacement-fixture"}};
        const auto pinnedElsewhere = saved + sibling + "MasterAddress = own.example.invalid\nMasterPort = 62031\n";
        reject(save(pinnedElsewhere, primary, rotate), "Password");
        reject(save(saved + sibling + "MasterPort = 62032\n", primary, rotate), "Password");
        assert(save(pinnedElsewhere, primary, {{"Password", "fixture-password"}}).empty());
        assert(save(pinnedElsewhere + "Password = independently-configured\n", primary, rotate).empty());
        assert(save(saved + sibling + "MasterAddress = OLD.EXAMPLE.INVALID\nMasterPort = 62031\n",
                    primary, rotate).empty());
        assert(save(saved + sibling, primary, rotate).empty());
    }
    else if (test == "network")
    {
        const std::string bm = "[MMDVMClient]\nMasterAddress = US.BrandMeister.Network\nMasterPort = 62031\n"
            "Callsign = N0AAA\nPassword = fixture-password\n";
        const auto legacy = bm + "Network = amcomm.network\n";
        assert(save(legacy, primary, {{"Description", "Legacy label"}}).empty());
        assert(save(legacy, primary, {}, true, true).empty());
        reject(save(legacy, primary, {}, true), "Network");
        reject(save(bm, primary, {{"Network", "amcomm.network"}}), "Network");
        reject(save(bm, primary, {{"Network", "custom-group"}}), "Network");
        reject(save(bm, primary, {{"MasterAddress", "3103.amcomm.network"}, {"Network", "brandmeister.network"},
                                 {"Password", "explicit-entry"}}), "Network");
        assert(save(bm, primary, {{"Network", "BrandMeister.Network"}}).empty());
        assert(save(base, primary, {{"MasterAddress", "notbrandmeister.network"}, {"Network", "amcomm.network"}}).empty());
        assert(save(base, primary, {{"MasterAddress", "2001:db8::1"}, {"Network", "custom-group"}}).empty());
        for (const std::string host : {"3102.repeater.net", "3103.repeater.net", "3104.repeater.net"})
        {
            assert(save(base, primary, {{"MasterAddress", host}, {"Network", "brandmeister.network"}}).empty());
            reject(save(base, primary, {{"MasterAddress", host}, {"Network", "amcomm.network"}}), "Network");
        }
        assert(save(base, primary, {{"MasterAddress", "3105.repeater.net"}, {"Network", "amcomm.network"}}).empty());
        reject(save(bm + sibling + "Network = amcomm.network\n", named, {}, true), "Network");
        reject(save(base + sibling + "Network = amcomm.network\n", primary,
                    {{"MasterAddress", "brandmeister.network"}}), "Network");
        assert(save(bm + sibling + "MasterAddress = own.example.invalid\n", primary,
                    {{"Network", "brandmeister.network"}}).empty());
    }
    else if (test == "frequency")
    {
        for (const std::string key : {"RxFreq", "TxFreq"})
        {
            assert(BMClientValueError(key, "40000000", {}) == nullptr);
            assert(BMClientValueError(key, "999999999", {}) == nullptr);
            assert(BMClientValueError(key, "1000000000", {}) != nullptr);
        }
    }
    else if (test == "effective-frequency")
    {
        const auto ready = base + "Password = fixture-password\n";
        for (const std::string key : {"RxFreq", "TxFreq"})
        {
            const auto legacy = ready + key + " = 1000000000\n";
            const auto overridden = legacy + sibling + key + " = 430000000\n";
            reject(save(overridden, named, {{key, ""}}), key);
            reject(save(legacy + sibling, named, {}, true), key);
            reject(save(legacy, primary, {}, true), key);
            reject(add(legacy, "brandmeister.network", 'A'), key);
            assert(save(legacy + sibling, named, {{"Description", "Legacy repair"}}).empty());
            assert(save(legacy + sibling, named, {{"Description", "Legacy repair"}}, true, true).empty());
            assert(save(legacy + sibling + key + " = 1000000000\n", named, {{key, ""}}).empty());
            assert(save(legacy + sibling, primary, {{key, "430000000"}}).empty());
            assert(save(legacy + sibling + key + " = 1100000000\n", primary, {{key, ""}},
                        false, false, true).empty());
            assert(save(ready + sibling + key + " = 430000000\n", named, {{key, ""}}).empty());
            assert(save(overridden, named, {}, true).empty());
        }
    }
    else if (test == "module-move-enable")
    {
        const auto wrongLabel = base + "Password = fixture-password\nNetwork = amcomm.network\nTG123 = B,TS2\n";
        const auto amcomm = sibling + "MasterAddress = master.amcomm.network\nNetwork = amcomm.network\nTG456 = A,TS2\n";
        for (const std::string host : {"master.brandmeister.network", "3102.repeater.net", "3103.repeater.net",
                                      "3104.repeater.net"})
        {
            auto ini = wrongLabel;
            ini.replace(ini.find("old.example.invalid"), std::string("old.example.invalid").size(), host);
            // The enabled BrandMeister client's old wrong label must not mask it.
            reject(save(ini + amcomm, named, {}, true, true, true, 'B'), "Cross-network module conflict");
            reject(save(ini + amcomm, named, {}, true, false, true, 'B'), "Cross-network module conflict");
            assert(save(ini + amcomm, named, {}, true, true, true, 'A').empty());
        }
        const std::string ipMaster = "[MMDVMClient]\nMasterAddress = 192.0.2.4\nMasterPort = 62031\n"
            "Callsign = N0AAA\nPassword = fixture-password\nNetwork = brandmeister.network\nTG123 = B,TS2\n";
        reject(save(ipMaster + amcomm, named, {}, true, false, true, 'B'), "Cross-network module conflict");
        auto customHost = wrongLabel;
        customHost.replace(customHost.find("old.example.invalid"), std::string("old.example.invalid").size(), "3105.repeater.net");
        assert(save(customHost + amcomm, named, {}, true, false, true, 'B').empty());
    }
    else if (test == "legacy-module-overlap")
    {
        const std::string bm = "[MMDVMClient]\nMasterAddress = 3102.repeater.net\nMasterPort = 62031\n"
            "Callsign = N0AAA\nPassword = fixture-password\nNetwork = brandmeister.network\nTG123 = A\n";
        const auto overlaid = bm + sibling + "MasterAddress = amcomm.network\nNetwork = amcomm.network\nTG456 = A,TS2\n";
        assert(save(overlaid, primary, {{"Description", "Legacy repair"}}, true, true, true).empty());
        assert(save(overlaid, primary, {}, true, true, true, 'B').empty());
    }
    else if (test == "module-add")
    {
        const std::string bm = "[MMDVMClient]\nMasterAddress = 3104.repeater.net\nMasterPort = 62031\n"
            "Callsign = N0AAA\nPassword = fixture-password\nNetwork = amcomm.network\nTG123 = A,TS2\n";
        reject(add(bm, "amcomm.network", 'A'), "Cross-network module conflict");
        assert(add(bm, "amcomm.network", 'B').empty());
    }
    else if (test == "fresh-amcomm")
    {
        const std::string fresh = "[MMDVMClient]\nEnable = false\n";
        assert(add(fresh, "amcomm.network", 'A').empty());
        const auto sections = BMReadClientSections(committed);
        const auto field = [&](const std::string &name, const std::string &key) {
            return BMResolvedField(sections, name, key, BMInheritance::None);
        };
        assert(field(primary, "Callsign").empty());
        assert(field("MMDVMClient.new", "Callsign") == "N0BBB");
        assert(field("MMDVMClient.new", "MasterAddress") == "3103.amcomm.network");
        assert(field("MMDVMClient.new", "MasterPort") == "62031");
        reject(add(fresh, "amcomm.network", 'A', ""), "Invalid Callsign");
        reject(add(fresh, "amcomm.network", 'A', "N0B\nBAD"), "Invalid Callsign");
    }
    else if (test == "custom-isolation")
    {
        const auto custom = base + "Password = fixture-password\nNetwork = fixture-dmr\nTG123 = A,TS2\n";
        const auto peer = sibling + "TG456 = B,TS2\n";
        reject(save(custom + peer, named, {}, true, true, true, 'A'), "module conflict");
        reject(save(custom + sibling + "TG456 = A,TS2\n", named, {}, true, false, true), "module conflict");
        assert(save(custom + peer, named, {}, true, false, true, 'B').empty());
        assert(save(custom + sibling + "TG456 = A,TS2\n", primary,
                    {{"Description", "Legacy overlap"}}, true, true, true).empty());
        reject(add(custom, "amcomm.network", 'A'), "module conflict");
        assert(add(custom, "amcomm.network", 'B').empty());
    }
    else if (test == "legacy-known-host-custom-label")
    {
        const std::string legacy = "[MMDVMClient]\nEnable = true\nMasterAddress = fixture.brandmeister.network\n"
            "MasterPort = 62031\nCallsign = N0AAA\nPassword = fixture-password\nNetwork = fixture-dmr\nTG123 = A,TS2\n";
        const auto preset = sibling + "MasterAddress = relay.example.test\nNetwork = brandmeister.network\n";
        reject(add(legacy, "brandmeister.network", 'A'), "Custom network module conflict");
        assert(add(legacy, "brandmeister.network", 'B').empty());
        assert(save(legacy + preset + "TG456 = A,TS2\n", primary,
                    {{"Description", "Keep legacy mapping"}}, true, true, true).empty());
    }
    else if (test == "admin-enable-isolation")
    {
        fixtureIni = base + "Network = fixture-dmr\nTG123 = A,TS2\nAdminDisabled = true\n" +
            sibling + "Network = amcomm.network\nTG456 = A,TS2\n";
        fixtureData = parseFixture(fixtureIni, primary, true, true);
        fixtureData.fields[MmdvmClientPrefix(1) + "AdminDisabled"] = "1";
        json cmd;
        cmd.fields = {{"name", primary}, {"disabled", "0"}};
        committed.clear();
        reject(BMConfigSetDisabled(cmd).text, "module conflict");
        assert(committed.empty());
        cmd.fields["disabled"] = "1";
        assert(BMConfigSetDisabled(cmd).text.empty());
        cmd.fields["disabled"] = "0";
        fixtureData.fields[MmdvmClientKeys(2).enable] = "0";
        assert(BMConfigSetDisabled(cmd).text.empty());
        assert(committed.find("AdminDisabled = false\n") != std::string::npos);
    }
    else if (test == "api-key")
    {
        const auto submit = [](const std::string &value) {
            committed.clear();
            fixtureIni = base;
            fixtureData = parseFixture(base, primary, false, false);
            json cmd, field;
            cmd.fields = {{"name", primary}, {"revision", "fixture-revision"}, {"settings", ""},
                          {"dmrid", "1234567"}, {"tg", "123"}, {"module", "A"}, {"ts", "2"}, {"enabled", "0"}};
            field.itemKey = "BrandMeisterApiKey";
            field.text = value;
            cmd.settings.push_back(field);
            return BMConfigSave(cmd).text;
        };
        const std::string token = "synthetic-header." + std::string(260, 'a') + "." + std::string(683, '_');
        assert(submit(token).empty());
        assert(committed.find("BrandMeisterApiKey = " + token + "\n") != std::string::npos);
        assert(BMClientValueError("BrandMeisterApiKey", std::string(4096, 'x'), {}) == nullptr);
        for (const auto &invalid : {std::string(4097, 'x'), token + "\r\n", token + "#x",
                                    token + ";x", " " + token, token + " "})
        {
            const auto error = submit(invalid);
            reject(error, "BrandMeisterApiKey");
            assert(error.find(token) == std::string::npos && error.find(invalid) == std::string::npos);
        }
        assert(BMClientValueError("Password", std::string(129, 'x'), {}) != nullptr);
    }
    else if (test == "description")
    {
        const std::string full = "Full repeater metadata!";
        assert(full.size() == 23 && BMClientValueError("Description", full, {}) == nullptr);
        assert(BMClientValueError("Description", std::string(120, 'x'), {}) == nullptr);
        assert(BMClientValueError("Description", std::string(121, 'x'), {}) != nullptr);
        assert(save(base, primary, {{"Description", full}}).empty());
        assert(committed.find("Description = " + full + "\n") != std::string::npos);
    }
    else assert(false);
}
'''
        with tempfile.TemporaryDirectory(prefix='mmdvm-backend-save-') as tmp:
            executable = Path(tmp) / 'check'
            subprocess.run(['g++', '-std=c++17', '-I', str(ROOT / 'source/reflector'),
                            '-x', 'c++', '-', '-o', str(executable)],
                           input=source, text=True, check=True, timeout=30)
            for scenario in ('target', 'dependents', 'password-rotation', 'network', 'frequency',
                             'effective-frequency', 'module-move-enable', 'legacy-module-overlap',
                             'module-add', 'fresh-amcomm', 'custom-isolation', 'legacy-known-host-custom-label',
                             'admin-enable-isolation', 'description', 'api-key'):
                with self.subTest(scenario=scenario):
                    subprocess.run([executable, scenario], check=True, timeout=5, cwd=tmp)

    @unittest.skipUnless(shutil.which('g++'), 'offline helper check requires g++')
    def test_effective_network_and_address_validation(self):
        # Compile the real dependency-free editor helpers before the JSON API
        # helpers. The full daemon smoke test covers the request and transaction.
        helpers = 'enum class BMInheritance' + between(
            'enum class BMInheritance', 'static bool BMClientBlockList')
        source = r'''
#include <arpa/inet.h>
#include <cassert>
#include <map>
#include <regex>
#include <sstream>
#include "MmdvmClientConfig.h"
''' + helpers + r'''
int main()
{
    const auto sections = BMReadClientSections(
        "[MMDVMClient]\r\nMasterAddress = master.example.invalid\r\n"
        "Network = AMCOMM.NETWORK # inherited only without a local master\r\n"
        "MasterPort = 62031\r\nRxFreq = 430000000\r\n"
        "[MMDVMClient.inherited]\r\n# Network = bogus\r\n"
        "[MMDVMClient.local]\r\nMasterAddress = fixture.master.brandmeister.network\r\n"
        "[MMDVMClient2]\r\nDescription = Test\r\n[Unrelated]\r\nNetwork = wrong\r\n");
    assert(BMEffectiveNetwork(sections, "MMDVMClient.inherited") == "amcomm.network");
    assert(BMEffectiveNetwork(sections, "MMDVMClient.local") == "brandmeister.network");
    assert(BMResolvedField(sections, "MMDVMClient.local", "MasterPort", BMInheritance::Named) == "62031");
    assert(BMResolvedField(sections, "MMDVMClient2", "MasterPort", BMInheritance::Named).empty());
    assert(BMResolvedField(sections, "MMDVMClient2", "RxFreq", BMInheritance::Additional) == "430000000");
    assert(BMMasterAddress("198.51.100.4") && BMMasterAddress("2001:db8::1"));
    assert(!BMMasterAddress("999.51.100.4") && !BMMasterAddress("example.invalid:62031"));
    assert(BMClientUrl("https://[2001:db8::1]:9443/?a=b"));
    assert(!BMClientUrl("https://host.invalid:65536/") && !BMClientUrl("https://user@host.invalid/"));
    assert(BMUnsignedInRange("62031", 1024, 65535));
    assert(!BMUnsignedInRange("62031x", 1024, 65535) && !BMUnsignedInRange("0", 1024, 65535));
    assert(!BMIsSecret("password") && BMIsSecret("Password"));
}
'''
        with tempfile.TemporaryDirectory(prefix='mmdvm-backend-test-') as tmp:
            executable = Path(tmp) / 'check'
            subprocess.run(['g++', '-std=c++17', '-I', str(ROOT / 'source/reflector'),
                            '-x', 'c++', '-', '-o', str(executable)],
                           input=source, text=True, check=True, timeout=30)
            subprocess.run([executable], check=True, timeout=5)


if __name__ == '__main__':
    unittest.main()
