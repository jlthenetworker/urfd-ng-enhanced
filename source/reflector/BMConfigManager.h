#pragma once

#include <nlohmann/json.hpp>
#include <mutex>

nlohmann::json BMConfigList();
nlohmann::json BMConfigSave(const nlohmann::json &cmd);
nlohmann::json BMConfigRemove(const nlohmann::json &cmd);

nlohmann::json BMConfigSetDisabled(const nlohmann::json &cmd);

bool BMRequiresRestart(
    const nlohmann::json &saved,
    const nlohmann::json &running);
bool BMListenerAutolinkRequiresRestart(
    const nlohmann::json &saved,
    const nlohmann::json &running);

std::mutex &BMConfigMutex();

nlohmann::json BMGeneralConfigList();

nlohmann::json BMGeneralConfigEdit(const nlohmann::json &cmd);

nlohmann::json BMGeneralBackups(const nlohmann::json &cmd);

nlohmann::json BMGeneralActivation(const nlohmann::json &cmd);
