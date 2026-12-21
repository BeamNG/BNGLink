-- Remembers per level which vehicle instances sync, the User/Traffic master switches, and UI prefs.

local M = {}

local logTag = 'BNGLink'
local prefsFileName = 'bnglink_prefs.json'

local defaultGroups = { user = true, traffic = false }

local cache = nil

local function getFilePath()
  return FS:getUserPath() .. prefsFileName
end

local function ensure()
  if cache then
    return cache
  end
  local file = io.open(getFilePath(), 'r')
  if file then
    local text = file:read('*a')
    file:close()
    local ok, data = pcall(jsonDecode, text)
    if ok and type(data) == 'table' then
      data.levels = type(data.levels) == 'table' and data.levels or {}
      cache = data
      return cache
    end
  end
  cache = { levels = {} }
  return cache
end

local function save()
  local path = getFilePath()
  local file = io.open(path, 'w')
  if not file then
    log('W', logTag, 'Could not write preferences file ' .. path)
    return
  end
  file:write(jsonEncode(ensure()))
  file:close()
end

local function isTrivial(section)
  if section.disabled and next(section.disabled) then
    return false
  end
  if not section.groups then
    return true
  end
  return section.groups.user == defaultGroups.user and section.groups.traffic == defaultGroups.traffic
end

local function prune(levels, levelName)
  local section = levels[levelName]
  if section and isTrivial(section) then
    levels[levelName] = nil
  end
end

local function isDisabled(levelName, token)
  if not levelName or not token then
    return false
  end
  local section = ensure().levels[levelName]
  return section ~= nil and section.disabled ~= nil and section.disabled[token] == true
end

local function setDisabledToken(levels, levelName, token, disabled)
  if not token then
    return false
  end
  local section = levels[levelName]
  if disabled and not (section and section.disabled and section.disabled[token]) then
    section = section or { disabled = {} }
    section.disabled = section.disabled or {}
    levels[levelName] = section
    section.disabled[token] = true
    return true
  elseif not disabled and section and section.disabled and section.disabled[token] then
    section.disabled[token] = nil
    return true
  end
  return false
end

local function setDisabled(levelName, token, disabled)
  if not levelName then
    return
  end
  local levels = ensure().levels
  if not setDisabledToken(levels, levelName, token, disabled) then
    return
  end
  prune(levels, levelName)
  save()
end

local function setDisabledMany(levelName, tokens, disabled)
  if not levelName then
    return
  end
  local levels = ensure().levels
  local changed = false
  for _, token in ipairs(tokens) do
    if setDisabledToken(levels, levelName, token, disabled) then
      changed = true
    end
  end
  if not changed then
    return
  end
  prune(levels, levelName)
  save()
end

local function isGroupEnabled(levelName, group)
  local section = levelName and ensure().levels[levelName]
  local groups = section and section.groups
  if groups and groups[group] ~= nil then
    return groups[group]
  end
  return defaultGroups[group] == true
end

local function setGroupEnabled(levelName, group, enabled)
  if not levelName or defaultGroups[group] == nil then
    return
  end
  local value = enabled and true or false
  if isGroupEnabled(levelName, group) == value then
    return
  end
  local levels = ensure().levels
  local section = levels[levelName] or { disabled = {} }
  levels[levelName] = section
  if not section.groups then
    section.groups = { user = defaultGroups.user, traffic = defaultGroups.traffic }
  end
  section.groups[group] = value
  prune(levels, levelName)
  save()
end

local function getAdvancedMode()
  return ensure().advancedMode == true
end

local function setAdvancedMode(enabled)
  local prefs = ensure()
  local value = enabled == true
  if prefs.advancedMode == value then
    return
  end
  prefs.advancedMode = value
  save()
end

M.isDisabled = isDisabled
M.setDisabled = setDisabled
M.setDisabledMany = setDisabledMany
M.isGroupEnabled = isGroupEnabled
M.setGroupEnabled = setGroupEnabled
M.getAdvancedMode = getAdvancedMode
M.setAdvancedMode = setAdvancedMode

return M
