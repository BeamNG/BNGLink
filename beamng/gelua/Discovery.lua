-- Discovery protocol for BNGLink.
-- Allows BNGLink endpoints to be discovered and selected by name and version.

local M = {}

local UDPComm
local socket
local discoveryPort = 6002
local version = '1.1.0'
local clock = 0
local pollAccum = 0
local endpoints = {}
local cachedEndpoints = {}
local dirty = false

local POLL_INTERVAL = 0.25
local ENDPOINT_TIMEOUT = 5
local MAX_DATAGRAMS_PER_POLL = 64
local MAX_BEACON_BYTES = 1024
local MAGIC = 'BNGD'

local function readBeacon(datagram)
  if type(datagram) ~= 'string' or #datagram > MAX_BEACON_BYTES or datagram:sub(1, #MAGIC) ~= MAGIC then
    return nil
  end
  local ok, data = pcall(jsonDecode, datagram:sub(#MAGIC + 1))
  if not ok or type(data) ~= 'table' or type(data.id) ~= 'string' then
    return nil
  end
  return data
end

local function applyBeacon(address, datagram)
  local data = readBeacon(datagram)
  if not data then
    return
  end

  if data.bye then
    if endpoints[data.id] then
      endpoints[data.id] = nil
      dirty = true
    end
    return
  end

  local host = tostring(address or ''):match('^(.+):%d+$')
  local port = UDPComm.parsePort(data.port)
  if not (host and port and type(data.name) == 'string') then
    return
  end

  local existing = endpoints[data.id]
  -- Prefer loopback when a local receiver broadcasts on both 127.0.0.1 and 255.255.255.255
  if existing and existing.host == '127.0.0.1' and host ~= '127.0.0.1' then
    host = '127.0.0.1'
  end

  local endpointVersion = tostring(data.version or '')
  if existing
      and existing.name == data.name
      and existing.version == endpointVersion
      and existing.host == host
      and existing.port == port then
    existing.lastSeen = clock
    return
  end

  endpoints[data.id] = {
    id = data.id,
    name = data.name,
    version = endpointVersion,
    host = host,
    port = port,
    address = host .. ':' .. tostring(port),
    versionMismatch = endpointVersion ~= version,
    lastSeen = clock,
  }
  dirty = true
end

local function pollSocket()
  local res = socket and socket:receive()
  if not res then
    return
  end
  for i, packet in ipairs(res) do
    if i > MAX_DATAGRAMS_PER_POLL then
      break
    end
    applyBeacon(packet[1], packet[2])
  end
end

local function expire()
  for id, endpoint in pairs(endpoints) do
    if clock - endpoint.lastSeen > ENDPOINT_TIMEOUT then
      endpoints[id] = nil
      dirty = true
    end
  end
end

local function endpointSort(a, b)
  if a.name == b.name then
    return a.id < b.id
  end
  return a.name < b.name
end

local function update(dt)
  clock = clock + dt
  pollAccum = pollAccum + dt
  if pollAccum < POLL_INTERVAL then
    return
  end
  pollAccum = 0
  pollSocket()
  expire()
end

local function getEndpoints()
  if not dirty then
    return cachedEndpoints
  end
  local result = {}
  for _, endpoint in pairs(endpoints) do
    result[#result + 1] = {
      id = endpoint.id,
      name = endpoint.name,
      version = endpoint.version,
      host = endpoint.host,
      port = endpoint.port,
      address = endpoint.address,
      versionMismatch = endpoint.versionMismatch,
    }
  end
  table.sort(result, endpointSort)
  cachedEndpoints = result
  dirty = false
  return cachedEndpoints
end

local function getEndpoint(id)
  return endpoints[id]
end

local function getVersion()
  return version
end

local function onExtensionLoaded()
  UDPComm = extensions.BNGLink_UDPComm
  discoveryPort = UDPComm.parsePort(os.getenv('BNGLINK_DISCOVERY_PORT')) or 6002
  socket = createNetworkServer('udp', discoveryPort)
end

local function onExtensionUnloaded()
  destroyNetworkServer('udp', discoveryPort)
  socket = nil
  endpoints = {}
  cachedEndpoints = {}
  dirty = false
end

M.onExtensionLoaded = onExtensionLoaded
M.onExtensionUnloaded = onExtensionUnloaded
M.update = update
M.getEndpoints = getEndpoints
M.getEndpoint = getEndpoint
M.getVersion = getVersion

return M
