local M = {}

local brokenBeams = {}
local damagedSwitches = {}
local pendingBeams = {}
local pendingSwitches = {}
local lastHiddenProps = {}
local watchedElectrics = {}
local lastElectrics = {}
local dirty = false
local fullSync = true
local checkProps = false

local function collectBeam(beam, includeBreak)
  if not beam then
    return
  end
  if includeBreak and not beam.disableMeshBreaking and obj:beamIsBroken(beam.cid) then
    local pair = {
      math.min(beam.id1, beam.id2),
      math.max(beam.id1, beam.id2),
    }
    brokenBeams[beam.cid] = pair
    pendingBeams[beam.cid] = pair
  end
  for switchId, switch in pairs(beam.deformSwitches or {}) do
    if damagedSwitches[switchId] ~= switch.dmgMat then
      damagedSwitches[switchId] = switch.dmgMat
      pendingSwitches[switchId] = switch.dmgMat
    end
  end
  checkProps = true
  dirty = true
end

local function collectHiddenProps()
  local hiddenProps = {}
  for pid, prop in pairs(v.data.props or {}) do
    if prop.hidden then
      hiddenProps[#hiddenProps + 1] = pid
    end
  end
  table.sort(hiddenProps)
  return hiddenProps
end

local function watchElectrics(keys)
  watchedElectrics = {}
  lastElectrics = {}
  local initial = {}
  local hasAny = false
  for _, key in ipairs(keys or {}) do
    watchedElectrics[#watchedElectrics + 1] = key
    local val = electrics and electrics.values and electrics.values[key]
    lastElectrics[key] = val
    if val ~= nil then
      initial[key] = val
      hasAny = true
    end
  end
  if hasAny then
    obj:queueGameEngineLua(
      'extensions.BNGLink_BNGLink.materialValuesCallback(' .. tostring(objectId) .. ',' ..
      serialize(initial) .. ')'
    )
  end
end

local function pollWatchedElectrics()
  if #watchedElectrics == 0 or not electrics or not electrics.values then
    return
  end
  local changed
  for i = 1, #watchedElectrics do
    local key = watchedElectrics[i]
    local val = electrics.values[key]
    if val ~= lastElectrics[key] then
      lastElectrics[key] = val
      changed = changed or {}
      changed[key] = val
    end
  end
  if changed then
    obj:queueGameEngineLua(
      'extensions.BNGLink_BNGLink.materialValuesCallback(' .. tostring(objectId) .. ',' ..
      serialize(changed) .. ')'
    )
  end
end

local function sendDamage()
  pollWatchedElectrics()
  if not dirty then
    return
  end

  local beamMap = fullSync and brokenBeams or pendingBeams
  local beamIds = tableKeysSorted(beamMap)
  local beams = {}
  for _, beamId in ipairs(beamIds) do
    beams[#beams + 1] = beamMap[beamId]
  end

  local switchMap = fullSync and damagedSwitches or pendingSwitches
  local switchIds = tableKeysSorted(switchMap)
  local switches = {}
  for _, switchId in ipairs(switchIds) do
    switches[#switches + 1] = {id = switchId, material = switchMap[switchId]}
  end

  local hiddenProps = (fullSync or checkProps) and collectHiddenProps() or lastHiddenProps
  lastHiddenProps = hiddenProps

  obj:queueGameEngineLua(
    'extensions.BNGLink_BNGLink.damageCallback(' .. tostring(objectId) .. ',' ..
    serialize({delta = not fullSync, brokenBeams = beams, switches = switches, hiddenProps = hiddenProps}) .. ')'
  )
  pendingBeams = {}
  pendingSwitches = {}
  fullSync = false
  checkProps = false
  dirty = false
end

local function clearDamage()
  brokenBeams = {}
  damagedSwitches = {}
  pendingBeams = {}
  pendingSwitches = {}
  lastHiddenProps = {}
  fullSync = true
  checkProps = true
  dirty = true
end

local function collectCurrentDamage()
  clearDamage()
  for _, beam in pairs(v.data.beams or {}) do
    if obj:beamIsBroken(beam.cid) then
      collectBeam(beam, true)
    end
  end
  for _, beamId in pairs(beamstate.deformGroupsTriggerBeam) do
    collectBeam(v.data.beams[beamId], false)
  end
end

local function onBeamBroke(id)
  collectBeam(v.data.beams[id], true)
end

local function onBeamDeformed(id)
  collectBeam(v.data.beams[id], false)
end

local function onReset()
  clearDamage()
end

local function onTorsionbarBroken()
  checkProps = true
  dirty = true
end

M.onExtensionLoaded = collectCurrentDamage
M.onBeamBroke = onBeamBroke
M.onBeamDeformed = onBeamDeformed
M.onTorsionbarBroken = onTorsionbarBroken
M.onReset = onReset
M.watchElectrics = watchElectrics
M.updateGFX = sendDamage

return M
