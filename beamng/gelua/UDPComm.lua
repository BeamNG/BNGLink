-- UDP transport to the receiver
-- bulk: large one-shot transfer, chunked, acked per chunk and spread across frames
-- stream, control, update: sent at once without acks; a lost chunk drops the whole transfer

local M = {}

local bit = require('bit')
local ffi = require('ffi')
local buffer = require('string.buffer')
local max, ceil, min = math.max, math.ceil, math.min

local function parsePort(value)
  local port = tonumber(value)
  return port and port >= 1 and port <= 65535 and port % 1 == 0 and port or nil
end

local socket

local beamngPort = parsePort(os.getenv('BNGLINK_BEAMNG_PORT')) or 6000
local receiverHost = os.getenv('BNGLINK_HOST') or '127.0.0.1'
local receiverPort = parsePort(os.getenv('BNGLINK_RECEIVER_PORT')) or 6001
local MAX_CHUNK = 1372
local BULK_WINDOW = 512
local BULK_BYTES_PER_FRAME = 2 * 1024 * 1024
local MAX_RECEIVE_DATAGRAMS_PER_FRAME = 2048
local RESEND_TIMEOUT = 0.1

local KIND_STREAM = 0
local KIND_BULK = 1
local KIND_CONTROL = 2
local KIND_UPDATE = 3

local transferId = 0
local sessionToken = nil
local sessionTokenLo, sessionTokenHi = 0, 0
local onReceive = nil

-- One bulk transfer at a time; bulkSentAt holds the send time of every unacked chunk in flight
local bulkBody, bulkLen, bulkId, bulkCount = nil, 0, 0, 0
local bulkNextChunk, bulkAckCount, bulkInFlight = 0, 0, 0
local bulkSentAt = {}
local bulkClock = 0

-- Bandwidth window, also per vehicle
local STAT_WINDOW = 3
local STAT_BUCKET = 0.5
local HEADER_BYTES = 28
local statBuckets = {}
local bulkStatVehicle = nil
local lastStatBucketIndex = nil
local receiverPrefix = receiverHost .. ':'

local function isBucketExpired(index)
  return (index + 1) * STAT_BUCKET <= bulkClock - STAT_WINDOW
end

local function statBucket()
  local index = math.floor(bulkClock / STAT_BUCKET)
  if index ~= lastStatBucketIndex then
    lastStatBucketIndex = index
    for oldIndex in pairs(statBuckets) do
      if isBucketExpired(oldIndex) then
        statBuckets[oldIndex] = nil
      end
    end
  end
  local bucket = statBuckets[index]
  if not bucket then
    bucket = {total = 0, vehicles = {}}
    statBuckets[index] = bucket
  end
  return bucket
end

local function recordWire(bytes)
  local bucket = statBucket()
  bucket.total = bucket.total + bytes
end

local function recordVehicle(vehicleId, bytes)
  local bucket = statBucket()
  local vehicles = bucket.vehicles
  vehicles[vehicleId] = (vehicles[vehicleId] or 0) + bytes
end

local function resetStats()
  statBuckets = {}
  bulkStatVehicle = nil
  lastStatBucketIndex = nil
end

local function u32le(value)
  return string.char(
    bit.band(value, 0xFF),
    bit.band(bit.rshift(value, 8), 0xFF),
    bit.band(bit.rshift(value, 16), 0xFF),
    bit.band(bit.rshift(value, 24), 0xFF)
  )
end

local function u32leDecode(s, pos)
  local a, b, c, d = s:byte(pos, pos + 3)
  return a + b * 256 + c * 65536 + d * 16777216
end

-- Staging buffer: BNG1(4) + kind(1) + pad(3) + sessionToken(8) + id(4) + chunk(4) + count(4) + payload
local KIND_BYTES = {
  [KIND_STREAM] = string.char(KIND_STREAM, 0, 0, 0),
  [KIND_BULK] = string.char(KIND_BULK, 0, 0, 0),
  [KIND_CONTROL] = string.char(KIND_CONTROL, 0, 0, 0),
  [KIND_UPDATE] = string.char(KIND_UPDATE, 0, 0, 0),
}
local headerMeta = ffi.new('uint32_t[3]')
local datagramBuf = buffer.new(HEADER_BYTES + MAX_CHUNK)

local tokenCounter = 0
local function clockSeed()
  local clock = os.clockhp and os.clockhp() or os.clock()
  return math.floor((tonumber(clock) or os.clock()) * 1e6)
end

local function mix32(x)
  x = bit.bxor(x, bit.rshift(x, 16))
  x = bit.tobit(x * 0x45d9f3b)
  x = bit.bxor(x, bit.rshift(x, 16))
  return x
end

local function newSessionToken()
  tokenCounter = tokenCounter + 1
  local t = bit.tobit(os.time())
  local c = bit.tobit(clockSeed())
  local lo = mix32(bit.bxor(t, bit.tobit(tokenCounter * 2654435761)))
  local hi = mix32(bit.bxor(c, bit.tobit(tokenCounter * 2246822519)))
  if lo == 0 and hi == 0 then
    lo = 1
  end
  local token = u32le(lo) .. u32le(hi)
  return token, u32leDecode(token, 1), u32leDecode(token, 5)
end

local function chunkCountLen(bodyLen)
  return max(1, ceil(bodyLen / MAX_CHUNK))
end

local function packDatagram(kind, id, chunk, count, body, bodyLen)
  local startOffset = chunk * MAX_CHUNK
  local chunkLen = min(MAX_CHUNK, bodyLen - startOffset)
  if chunkLen < 0 then chunkLen = 0 end
  headerMeta[0] = id
  headerMeta[1] = chunk
  headerMeta[2] = count
  datagramBuf:reset()
  datagramBuf:put('BNG1', KIND_BYTES[kind], sessionToken)
  datagramBuf:putcdata(headerMeta, 12)
  if chunkLen > 0 then
    if startOffset == 0 and chunkLen == bodyLen then
      datagramBuf:put(body)
    else
      datagramBuf:put(body:sub(startOffset + 1, startOffset + chunkLen))
    end
  end
  return datagramBuf:get(), chunkLen
end

local function sendImmediate(kind, payload)
  transferId = transferId + 1
  local bodyLen = #payload
  local count = chunkCountLen(bodyLen)
  local wire = 0
  for chunk = 0, count - 1 do
    local datagram, chunkLen = packDatagram(kind, transferId, chunk, count, payload, bodyLen)
    socket:send(datagram, receiverHost, receiverPort)
    wire = wire + HEADER_BYTES + chunkLen
  end
  recordWire(wire)
  return wire
end

-- vehicleBytes maps vehicle id to its block size within the payload
local function sendStream(payload, vehicleBytes)
  sendImmediate(KIND_STREAM, payload)
  if vehicleBytes then
    for vehicleId, bytes in pairs(vehicleBytes) do
      recordVehicle(vehicleId, bytes)
    end
  end
end

local function sendControl(message)
  sendImmediate(KIND_CONTROL, message)
end

local function sendUpdate(payload, meta)
  local metaJson = jsonEncode(meta)
  local wire = sendImmediate(KIND_UPDATE, u32le(#metaJson) .. metaJson .. payload)
  if meta.vehicleId then
    recordVehicle(meta.vehicleId, wire)
  end
end

local function resetBulk(body)
  bulkBody = body
  bulkLen = body and #body or 0
  bulkCount = body and chunkCountLen(bulkLen) or 0
  bulkNextChunk, bulkAckCount, bulkInFlight = 0, 0, 0
  bulkSentAt = {}
  bulkStatVehicle = nil
end

-- Returns false while the previous bulk transfer is still in progress
local function sendBulk(payload, meta)
  if bulkBody then
    return false
  end

  transferId = transferId + 1
  bulkId = transferId
  local metaJson = jsonEncode(meta)
  resetBulk(u32le(#metaJson) .. metaJson .. payload)
  bulkStatVehicle = meta.vehicleId
  return true
end

local function cancelBulk()
  resetBulk(nil)
end

-- Returns the number of payload bytes sent
local function sendBulkChunk(chunk)
  local datagram, chunkLen = packDatagram(KIND_BULK, bulkId, chunk, bulkCount, bulkBody, bulkLen)
  socket:send(datagram, receiverHost, receiverPort)
  local wire = HEADER_BYTES + chunkLen
  recordWire(wire)
  if bulkStatVehicle then
    recordVehicle(bulkStatVehicle, wire)
  end
  if not bulkSentAt[chunk] then
    bulkInFlight = bulkInFlight + 1
  end
  bulkSentAt[chunk] = bulkClock
  return chunkLen
end

-- Acks of chunks no longer in flight are duplicates of resent chunks
local function handleAck(datagram)
  if #datagram < 20
      or u32leDecode(datagram, 5) ~= sessionTokenLo
      or u32leDecode(datagram, 9) ~= sessionTokenHi then
    return
  end
  local chunk = u32leDecode(datagram, 17)
  if not bulkBody or u32leDecode(datagram, 13) ~= bulkId or not bulkSentAt[chunk] then
    return
  end

  bulkSentAt[chunk] = nil
  bulkInFlight = bulkInFlight - 1
  bulkAckCount = bulkAckCount + 1
  if bulkAckCount >= bulkCount then
    resetBulk(nil)
  end
end

local function pollReceive()
  local res = socket:receive()
  if not res then
    return
  end

  for i, v in ipairs(res) do
    if i > MAX_RECEIVE_DATAGRAMS_PER_FRAME then
      break
    end
    local sender = v[1]
    if type(sender) == 'string' and sender:find(receiverPrefix, 1, true) == 1 then
      local datagram = v[2]
      local b1, b2, b3, b4 = datagram:byte(1, 4)
      if b1 == 66 and b2 == 78 and b3 == 71 and b4 == 65 then
        handleAck(datagram)
      elseif onReceive then
        onReceive(datagram)
      end
    end
  end
end

-- Timed out chunks are resent first, then new chunks fill the window, both within the per-frame byte budget
local function onPreRender(dtReal)
  bulkClock = bulkClock + dtReal
  pollReceive()

  if not bulkBody then
    return
  end

  local budget = BULK_BYTES_PER_FRAME
  for chunk, sentAt in pairs(bulkSentAt) do
    if budget <= 0 then
      break
    end
    if bulkClock - sentAt > RESEND_TIMEOUT then
      budget = budget - sendBulkChunk(chunk)
    end
  end
  while budget > 0 and bulkNextChunk < bulkCount and bulkInFlight < BULK_WINDOW do
    budget = budget - sendBulkChunk(bulkNextChunk)
    bulkNextChunk = bulkNextChunk + 1
  end
end

local function setOnReceive(fn)
  onReceive = fn
end

local function getSettings()
  return {beamngPort = beamngPort, receiverHost = receiverHost, receiverPort = receiverPort}
end

-- Payload bytes of vehicles that sent nothing in the window are absent from vehicles
local function getBandwidthStats()
  local total = 0
  local vehicleShares = {}
  for index, bucket in pairs(statBuckets) do
    if isBucketExpired(index) then
      statBuckets[index] = nil
    else
      total = total + bucket.total
      for vehicleId, bytes in pairs(bucket.vehicles) do
        vehicleShares[vehicleId] = (vehicleShares[vehicleId] or 0) + bytes
      end
    end
  end

  local vehicles = {}
  for vehicleId, bytes in pairs(vehicleShares) do
    vehicles[vehicleId] = bytes / STAT_WINDOW
  end
  return {windowSeconds = STAT_WINDOW, totalBps = total / STAT_WINDOW, vehicles = vehicles}
end

local function configure(settings)
  local newBeamngPort, newReceiverPort = parsePort(settings.beamngPort), parsePort(settings.receiverPort)
  local newReceiverHost = settings.receiverHost
  if not (newBeamngPort and newReceiverPort and type(newReceiverHost) == 'string' and newReceiverHost ~= '') then
    return false
  end

  if newBeamngPort ~= beamngPort then
    destroyNetworkServer('udp', beamngPort)
    socket = createNetworkServer('udp', newBeamngPort)
  end
  beamngPort, receiverHost, receiverPort = newBeamngPort, newReceiverHost, newReceiverPort
  receiverPrefix = receiverHost .. ':'
  transferId = 0
  sessionToken, sessionTokenLo, sessionTokenHi = newSessionToken()
  resetBulk(nil)
  resetStats()
  return true
end

local function onExtensionLoaded()
  sessionToken, sessionTokenLo, sessionTokenHi = newSessionToken()
  socket = createNetworkServer('udp', beamngPort)
end

local function onExtensionUnloaded()
  destroyNetworkServer('udp', beamngPort)
  transferId = 0
  sessionToken, sessionTokenLo, sessionTokenHi = nil, 0, 0
  resetBulk(nil)
  onReceive = nil
end

M.onExtensionLoaded = onExtensionLoaded
M.onExtensionUnloaded = onExtensionUnloaded
M.onPreRender = onPreRender
M.sendBulk = sendBulk
M.cancelBulk = cancelBulk
M.sendStream = sendStream
M.sendControl = sendControl
M.sendUpdate = sendUpdate
M.setOnReceive = setOnReceive
M.getSettings = getSettings
M.configure = configure
M.parsePort = parsePort
M.getBandwidthStats = getBandwidthStats
M.resetStats = resetStats

return M