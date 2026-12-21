<template>
  <div ref="rootEl" class="bnglink">
    <div class="bnglink-content">
      <div class="bnglink-header">
        <div class="bnglink-header-main">
          <BngCardHeading type="ribbon">BNGLink</BngCardHeading>
          <span v-if="showBandwidth" class="bnglink-bandwidth">
            Bandwidth: {{ formatBandwidth(state.bandwidth.totalBps) }}
          </span>
        </div>
        <span class="bnglink-status" :class="{ connected: state.connected }">
          <BngIcon :type="state.connected ? icons.link : icons.unlink" />
          {{ state.connected ? `Connected to ${state.connectedTo}` : "Disconnected" }}
        </span>
      </div>

      <BngGroupPanel title="Connection settings">
        <template #actions>
          <div class="bnglink-advanced-toggle">
            <span>Advanced</span>
            <BngSwitch :model-value="state.advancedMode" @update:model-value="call('setAdvancedMode', $event)" />
          </div>
        </template>
        <template v-if="!state.advancedMode">
          <BngRow label="Receiver">
            <BngDropdown
              :model-value="state.selectedEndpointId"
              :items="endpointItems"
              @valueChanged="selectEndpoint"
            />
          </BngRow>
          <div v-if="selectedEndpoint?.versionMismatch" class="bnglink-warning">
            Receiver version {{ selectedEndpoint.version || "unknown" }} differs from BeamNG BNGLink {{ state.version }}.
          </div>
        </template>
        <template v-else>
          <!-- Not a BngRow: a row forwards activation to a single control -->
          <div v-for="endpoint in ENDPOINTS" :key="endpoint.label" class="bnglink-endpoint">
            <span>{{ endpoint.label }}</span>
            <BngInput
              v-if="endpoint.hostKey"
              :model-value="connection[endpoint.hostKey]"
              prefix="IP"
              :show-external-button="false"
              @update:model-value="setConnectionValue(endpoint.hostKey, $event)"
              @blur="applyConnectionSettings"
              @enter="applyConnectionSettings"
            />
            <BngInput
              class="bnglink-port"
              :model-value="connection[endpoint.portKey]"
              type="number"
              :min="1"
              :max="65535"
              no-spinners
              prefix="Port"
              :show-external-button="false"
              @update:model-value="setConnectionValue(endpoint.portKey, $event)"
              @blur="applyConnectionSettings"
              @enter="applyConnectionSettings"
            />
          </div>
        </template>
      </BngGroupPanel>

      <BngGroupPanel title="Sync settings">
        <BngRow
          label="Sync camera"
          tooltip="Streams the active BeamNG camera (position, rotation, FOV and depth of field) to a dedicated camera in the receiver."
        >
          <BngSwitch :model-value="state.syncCamera" @update:model-value="call('setSyncCamera', $event)" />
        </BngRow>
        <BngRow
          label="Smooth digital dashboards"
          tooltip="Enables 24FPS for digital dashboards. WARNING : This can significantly reduce the game's framerate."
        >
          <BngSwitch :model-value="state.smoothDashboards" @update:model-value="call('setSmoothDashboards', $event)" />
        </BngRow>
        <BngGroupPanel title="Vehicles">
          <template #actions>
            <BngButton
              class="bnglink-switch-all small"
              :icon="icons.arrowsShuffle"
              :accent="ACCENTS.custom_old"
              :disabled="!state.vehicles.length"
              @click="switchAll"
            >
              Switch all
            </BngButton>
          </template>
          <div class="bnglink-vehicles">
            <template v-for="section in sections" :key="section.key">
              <div class="bnglink-section">
                <BngButton
                  class="bnglink-section-toggle"
                  :icon="collapsed[section.key] ? icons.arrowSmallRight : icons.arrowSmallDown"
                  :accent="ACCENTS.ghost"
                  :title="collapsed[section.key] ? 'Expand' : 'Collapse'"
                  @click="toggleSection(section.key)"
                />
                <span class="bnglink-section-title">{{ section.label }} ({{ section.vehicles.length }})</span>
                <BngSwitch
                  class="bnglink-section-switch"
                  :model-value="state.groupSwitches[section.key]"
                  :title="`Toggle every ${section.label} vehicle`"
                  @update:model-value="call('setGroupSyncEnabled', section.key, $event)"
                />
              </div>
              <template v-if="!collapsed[section.key]">
                <BngRow
                  v-for="vehicle in section.vehicles"
                  :key="vehicle.id"
                  :class="{ 'bnglink-driven': vehicle.driven, 'bnglink-inactive': !vehicle.active }"
                  :label="`${vehicle.id} - ${vehicle.name}`"
                >
                  <div class="bnglink-row-end">
                    <span v-if="showBandwidth" class="bnglink-bandwidth">{{ bandwidthLabel(vehicle.id) }}</span>
                    <BngSwitch
                      :model-value="vehicle.enabled"
                      @update:model-value="call('setVehicleSyncEnabled', vehicle.id, $event)"
                    />
                  </div>
                </BngRow>
              </template>
            </template>
            <div v-if="!state.vehicles.length" class="bnglink-empty">No vehicles in the scene</div>
          </div>
        </BngGroupPanel>
      </BngGroupPanel>
    </div>

    <PauseTabFooter>
      <BngButton
        class="bnglink-action"
        :accent="state.liveSync ? ACCENTS.attention : ACCENTS.main"
        :icon="state.liveSync ? icons.square : icons.play"
        :disabled="linkActionsDisabled"
        @click="call(state.liveSync ? 'stopRealtime' : 'startRealtime')"
      >
        {{ state.liveSync ? "Stop live sync" : "Start live sync" }}
      </BngButton>
      <BngButton
        class="bnglink-action"
        :accent="ACCENTS.secondary"
        :icon="icons.sync"
        :disabled="state.resyncing || linkActionsDisabled"
        @click="call('resync')"
      >
        {{ state.resyncing ? "Resyncing..." : "Resync link" }}
      </BngButton>
    </PauseTabFooter>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, reactive, ref } from "vue"
import {
  ACCENTS,
  BngButton,
  BngCardHeading,
  BngGroupPanel,
  BngIcon,
  BngInput,
  BngDropdown,
  BngRow,
  BngSwitch,
  icons,
} from "@/common/components/base"
import PauseTabFooter from "@/modules/pause/components/PauseTabFooter.vue"
import { run as runLua } from "@/bridge/libs/Lua.js"

const LUA_BACKEND = "extensions.BNGLink_BNGLink"
const POLL_INTERVAL_MS = 500

// BeamNG listens on any interface, so only the receiver has an IP
const ENDPOINTS = [
  { label: "BeamNG", portKey: "beamngPort" },
  { label: "Receiver", hostKey: "receiverHost", portKey: "receiverPort" },
]

// Display order of the two vehicle lists, each list header carries a master switch
const GROUPS = [
  { key: "user", label: "User" },
  { key: "traffic", label: "Traffic" },
]

const rootEl = ref(null)

const state = reactive({
  connected: false,
  connectedTo: "",
  vehicles: [],
  liveSync: false,
  resyncing: false,
  syncCamera: false,
  smoothDashboards: false,
  advancedMode: false,
  endpoints: [],
  selectedEndpointId: null,
  version: "",
  bandwidth: { windowSeconds: 0, totalBps: 0, vehicles: {} },
  groupSwitches: { user: true, traffic: false },
})

const connection = reactive({
  beamngPort: 0,
  receiverHost: "",
  receiverPort: 0,
})

const collapsed = reactive({})

let pollTimer
let pauseMainCard
// Set while the user edits the connection fields, so polling doesn't overwrite them
let connectionDirty = false
let refreshInFlight = false

const showBandwidth = computed(() => state.liveSync || state.resyncing)

const endpointItems = computed(() => {
  if (!state.endpoints.length) {
    return [{ label: "No receivers found", value: "", disabled: true }]
  }
  return state.endpoints.map((endpoint) => {
    const version = `v${endpoint.version || "unknown"}`
    return {
      label: endpoint.name,
      value: endpoint.id,
      detail: endpoint.versionMismatch ? `${version} (mismatch)` : version,
    }
  })
})

const selectedEndpoint = computed(() => state.endpoints.find((endpoint) => endpoint.id === state.selectedEndpointId))

const linkActionsDisabled = computed(() => !state.advancedMode && !selectedEndpoint.value)

const sortedVehicles = computed(() => [...state.vehicles].sort((a, b) => a.id - b.id))

const sections = computed(() =>
  GROUPS.map(({ key, label }) => ({
    key,
    label,
    vehicles: sortedVehicles.value.filter((vehicle) => (vehicle.group ?? "user") === key),
  })).filter((section) => section.vehicles.length),
)

function formatBandwidth(bytesPerSecond) {
  if (!bytesPerSecond) return "-"
  if (bytesPerSecond >= 1024 * 1024) return `${(bytesPerSecond / (1024 * 1024)).toFixed(1)} MB/s`
  if (bytesPerSecond >= 1024) return `${Math.round(bytesPerSecond / 1024)} KB/s`
  return `${Math.round(bytesPerSecond)} B/s`
}

function bandwidthLabel(vehicleId) {
  return formatBandwidth(state.bandwidth.vehicles[vehicleId])
}

function toggleSection(key) {
  collapsed[key] = !collapsed[key]
}

// One button for both directions: turns every individual switch on when any is off, off when all are on
async function switchAll() {
  const enable = !sortedVehicles.value.every((vehicle) => vehicle.enabled)
  await call("setAllVehiclesSyncEnabled", enable)
}

async function selectEndpoint(endpointId) {
  if (!endpointId) return
  await call("selectEndpoint", endpointId)
}

function listEqual(a, b, keys) {
  if (a.length !== b.length) return false
  for (let i = 0; i < a.length; i++) {
    for (let j = 0; j < keys.length; j++) {
      if (a[i][keys[j]] !== b[i][keys[j]]) return false
    }
  }
  return true
}

const ENDPOINT_KEYS = ["id", "name", "version", "address"]
const VEHICLE_KEYS = ["id", "name", "enabled", "active", "driven", "group"]

async function refreshState() {
  if (refreshInFlight) return
  refreshInFlight = true
  try {
    const next = await runLua(`${LUA_BACKEND}.getUiState`, [], {})
    if (!next) return
    const {
      connection: nextConnection,
      endpoints: rawEndpoints,
      vehicles: rawVehicles,
      groupSwitches: nextGroups,
      bandwidth: nextBandwidth,
      ...nextState
    } = next
    const nextEndpoints = Array.isArray(rawEndpoints) ? rawEndpoints : []
    if (!listEqual(state.endpoints, nextEndpoints, ENDPOINT_KEYS)) {
      state.endpoints = nextEndpoints
    }
    const nextVehicles = Array.isArray(rawVehicles) ? rawVehicles : []
    if (!listEqual(state.vehicles, nextVehicles, VEHICLE_KEYS)) {
      state.vehicles = nextVehicles
    }
    if (nextGroups) {
      if (state.groupSwitches.user !== nextGroups.user) state.groupSwitches.user = nextGroups.user
      if (state.groupSwitches.traffic !== nextGroups.traffic) state.groupSwitches.traffic = nextGroups.traffic
    }
    if (nextBandwidth && (nextState.liveSync || nextState.resyncing || state.bandwidth.totalBps !== 0)) {
      state.bandwidth = nextBandwidth
    }
    Object.assign(state, nextState)
    if (!connectionDirty) Object.assign(connection, nextConnection)
  } finally {
    refreshInFlight = false
  }
}

async function call(functionName, ...args) {
  await runLua(`${LUA_BACKEND}.${functionName}`, args, {})
  await refreshState()
}

function setConnectionValue(key, value) {
  connection[key] = value
  connectionDirty = true
}

// Invalid values are rejected by Lua and replaced by the active settings on refresh
function applyConnectionSettings() {
  if (!connectionDirty) return
  connectionDirty = false
  call("setConnectionSettings", connection)
}

onMounted(() => {
  // The pause card scrolls (overflow-y: auto, which also scrolls sideways) and mod tabs can't opt out through a card class
  pauseMainCard = rootEl.value?.closest(".pause-main-card")
  if (pauseMainCard) pauseMainCard.style.overflowY = "visible"
  refreshState()
  pollTimer = window.setInterval(refreshState, POLL_INTERVAL_MS)
})

onUnmounted(() => {
  window.clearInterval(pollTimer)
  if (pauseMainCard) pauseMainCard.style.overflowY = ""
})
</script>

<style scoped lang="scss">
.bnglink {
  display: flex;
  flex-direction: column;
  width: 100%;
  height: 100%;
  min-height: 0;
  color: var(--bng-off-white);

  :deep(.pause-tab-footer) {
    padding: 0.75rem;
  }

  :deep(.pause-tab-footer-primary) {
    gap: 0.5rem;
  }
}

.bnglink-content {
  display: flex;
  flex-direction: column;
  flex: 1 1 auto;
  gap: 0.75em;
  min-height: 0;
  padding: 0.5em 0.75em;
  overflow-y: auto;
}

.bnglink-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 1em;
}

// The total stacks under the ribbon title, so it never competes with the status text for the row
.bnglink-header-main {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  min-width: 0;
}

.bnglink-status {
  display: inline-flex;
  align-items: center;
  gap: 0.35em;
  color: var(--bng-cool-gray-300);

  &.connected {
    color: var(--bng-add-green-400);
  }
}

.bnglink-advanced-toggle {
  display: flex;
  align-items: center;
  gap: 0.5em;
}

.bnglink-warning {
  padding: 0.25em 0.5em;
  color: var(--bng-orange-300);
}

.bnglink-endpoint {
  display: grid;
  grid-template-columns: 6em 1fr 9em;
  align-items: center;
  gap: 0.5em;
  margin: 0.25em;
  padding: 0.25em 0.25em 0.25em 0.5em;
}

.bnglink-port {
  grid-column: 3;
}

.bnglink-vehicles {
  display: flex;
  flex-direction: column;
  max-height: 20em;
  overflow-y: auto;
}

.bnglink-section {
  display: flex;
  align-items: center;
  gap: 0.25em;
  padding: 0.25em 0.5em;
}

.bnglink-section-toggle {
  --bng-button-margin: 0;
}

.bnglink-section-title {
  color: var(--bng-off-white);
  font-weight: 600;
}

.bnglink-section-switch {
  margin-left: auto;
}

.bnglink-row-end {
  display: flex;
  align-items: center;
  gap: 0.75em;
}

.bnglink-bandwidth {
  min-width: 5em;
  text-align: right;
  color: var(--bng-cool-gray-300);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.bnglink-header .bnglink-bandwidth {
  min-width: 0;
}

.bnglink-switch-all {
  --bng-button-margin: 0;
  --bng-button-min-width: 0;
  --bng-button-custom-enabled: var(--bng-cool-gray-750);
  --bng-button-custom-enabled-opacity: 0.6;
  --bng-button-custom-hover: var(--bng-cool-gray-700);
  --bng-button-custom-hover-opacity: 1;
  --bng-button-custom-active: var(--bng-cool-gray-900);
  --bng-button-custom-active-opacity: 1;
  --bng-button-custom-disabled: var(--bng-cool-gray-750);
  --bng-button-custom-disabled-opacity: 0.3;
  --bng-button-custom-border-enabled: var(--bng-cool-gray-750);
  --bng-button-custom-border-hover: var(--bng-cool-gray-600);
  --bng-button-custom-border-active: var(--bng-cool-gray-900);
  --bng-button-custom-text-enabled-color: var(--bng-off-white);
  --bng-button-custom-text-hover-color: var(--bng-off-white);
  --bng-button-custom-text-active-color: var(--bng-off-white);
}

.bnglink-driven {
  --bng-bg-enabled: var(--bng-cool-gray-650);
  --bng-bg-enabled-opacity: 1;
  box-shadow: inset 0.15em 0 0 var(--bng-add-green-400);
}

.bnglink-inactive {
  opacity: 0.45;
}

.bnglink-empty {
  padding: 0.75em 0.5em;
  color: var(--bng-cool-gray-400);
}

.bnglink-action {
  flex: 1 1 0;
  --bng-button-margin: 0;
  --bng-button-max-width: 100%;
  --bng-button-padding-top: 0.75em;
  --bng-button-padding-bottom: 0.75em;
  font-size: 1.1em;
}
</style>
