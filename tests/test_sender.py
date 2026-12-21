# End to end: the real Lua sender (LuaJIT through lupa) against engine_mock.lua, decoded by bnglink.

import json
import unittest

import lua_sender

VEHICLE_EXTENSION_PATH = lua_sender.ROOT / 'beamng' / 'vlua' / 'BNGLink.lua'


def vehicles_by_id(bng):
    return {int(v['id']): v for v in bng.getUiState()['vehicles'].values()}


@unittest.skipIf(lua_sender.LuaRuntime is None, 'needs lupa (pip install lupa)')
class SenderTests(unittest.TestCase):
    def start(self, vehicle_order=None):
        sender = lua_sender.LuaSender()
        if vehicle_order:
            sender.execute(f'harness.vehicleOrder = {vehicle_order}')
        sender.lua.globals().extensions.load('BNGLink_BNGLink')
        bng = sender.ext('BNGLink_BNGLink')
        bng.initContent()
        sender.run(60)
        return sender, bng

    def test_scenario_delivers_every_message_kind(self):
        sender = lua_sender.LuaSender()
        lua_sender.run_scenario(sender)

        self.assertEqual([], sender.errors())
        counts = {}
        for name, _ in sender.receiver.messages:
            counts[name] = counts.get(name, 0) + 1
        for name in ('init', 'sync', 'paint_update', 'texture_update', 'material_update', 'control'):
            self.assertGreater(counts.get(name, 0), 0, name)
        self.assertTrue(sender.receiver.dropped)

    def test_repeated_vehicle_reuses_cached_geometry_and_textures(self):
        sender, _ = self.start()

        first, second = sender.messages('init')[:2]
        self.assertEqual(first['geometry_key'], second['geometry_key'])
        self.assertIs(first['parts'][0]['verts'], second['parts'][0]['verts'])
        self.assertEqual(len(first['textures']), len(second['textures']))

    def test_session_reset_and_vehicle_removal_controls(self):
        sender, bng = self.start()
        self.assertIn('session_reset', sender.messages('control'))

        bng.startRealtime()
        bng.onVehicleDestroyed(10)
        sender.run(2)

        self.assertIn('vehicle_removed 10', sender.messages('control'))
        self.assertTrue(all(
            vehicle['vehicle_id'] != 10
            for syncs in sender.messages('sync')[-2:]
            for vehicle in syncs
        ))

    def test_sync_matches_init_layout(self):
        sender, bng = self.start()
        bng.startRealtime()
        sender.run(5)

        inits = {init['vehicle_id']: init for init in sender.messages('init')}
        syncs = sender.messages('sync')
        self.assertTrue(syncs)
        for vehicles in syncs:
            for vehicle in vehicles:
                init = inits[vehicle['vehicle_id']]
                self.assertEqual(len(init['node_ids']), len(vehicle['node_raw']))
                self.assertEqual(len(init['props']), len(vehicle['prop_mats']))
                self.assertGreater(vehicle['sim_time'], 0.0)

    def test_damage_state_is_included_in_sync(self):
        sender, bng = self.start('{10}')
        bng.startRealtime()
        update_count = len(sender.messages('material_update'))
        sender.execute(
            "extensions.BNGLink_BNGLink.damageCallback(10, {"
            "brokenBeams={{100, 101}}, "
            "switches={{id=99, material='headlight_on'}}, "
            "hiddenProps={1}})"
        )
        sender.run(2)

        sync = sender.messages('sync')[-1][0]
        self.assertEqual([[0, 1]], sync['broken_beams'].tolist())
        self.assertEqual([1], sync['hidden_props'].tolist())
        self.assertEqual([[99, 7]], sync['damaged_switches'].tolist())
        # Damage switches travel solely in sync, never as material_update
        self.assertEqual(update_count, len(sender.messages('material_update')))

        sender.execute(
            "extensions.BNGLink_BNGLink.damageCallback(10, {"
            "brokenBeams={}, switches={}, hiddenProps={}})"
        )
        sender.run(2)
        sync = sender.messages('sync')[-1][0]
        self.assertEqual([], sync['broken_beams'].tolist())
        self.assertEqual([], sync['damaged_switches'].tolist())
        self.assertEqual(update_count, len(sender.messages('material_update')))

    def test_vehicle_reset_clears_damage_before_beamstate_reset(self):
        lua = lua_sender.LuaRuntime(encoding='latin-1')
        lua.execute("""
            queued = {}
            objectId = 10
            obj = {
              broken = true,
              beamIsBroken = function(self) return self.broken end,
              queueGameEngineLua = function(self, command) queued[#queued + 1] = command end,
            }
            v = {data = {
              beams = {
                [1] = {
                  cid = 1, id1 = 100, id2 = 101,
                  deformSwitches = {[7] = {dmgMat = 'glass_dmg'}},
                },
              },
              props = {},
            }}
            beamstate = {deformGroupsTriggerBeam = {glass = 1}}
            tableKeysSorted = function(values)
              local keys = {}
              for key in pairs(values) do keys[#keys + 1] = key end
              table.sort(keys)
              return keys
            end
            serialize = function(data)
              return tostring(#data.brokenBeams) .. ':' .. tostring(#data.switches)
            end
        """)
        extension = lua.execute(f'return dofile("{VEHICLE_EXTENSION_PATH.as_posix()}")')

        extension.onExtensionLoaded()
        extension.updateGFX(0)
        self.assertTrue(lua.globals().queued[1].endswith('1:1)'))

        lua.globals().obj.broken = False
        extension.onReset()
        extension.updateGFX(0)
        self.assertTrue(lua.globals().queued[2].endswith('0:0)'))

    def test_ui_state_and_vehicle_sync_toggle(self):
        sender, bng = self.start()

        state = bng.getUiState()
        self.assertFalse(state['connected'])
        self.assertEqual('127.0.0.1:6001', state['connectedTo'])
        self.assertEqual('Mock Vehicle', state['vehicles'][1]['name'])
        self.assertTrue(state['vehicles'][1]['enabled'])
        self.assertTrue(state['vehicles'][1]['active'])
        self.assertTrue(state['vehicles'][1]['driven'])

        self.assertFalse(bng.setConnectionSettings(sender.lua.table_from({'beamngPort': 0, 'receiverHost': ''})))
        self.assertTrue(bng.setConnectionSettings(sender.lua.table_from({
            'beamngPort': 6000,
            'receiverHost': '127.0.0.3',
            'receiverPort': 6101,
        })))
        self.assertEqual('127.0.0.3:6101', bng.getUiState()['connectedTo'])

        controls = len(sender.messages('control'))
        bng.setVehicleSyncEnabled(10, False)
        sender.run(5)
        # Selections are per vehicle instance, so the same-model twin keeps its own switch
        state = bng.getUiState()
        self.assertFalse(state['vehicles'][1]['enabled'])
        self.assertFalse(state['vehicles'][1]['active'])
        self.assertTrue(state['vehicles'][2]['enabled'])
        self.assertTrue(state['vehicles'][2]['active'])
        self.assertEqual(controls, len(sender.messages('control')))
        bng.setVehicleSyncEnabled(10, True)
        sender.run(5)
        state = bng.getUiState()
        self.assertTrue(state['vehicles'][1]['enabled'])
        self.assertTrue(state['vehicles'][2]['enabled'])

        bng.startRealtime()
        sender.run(5)
        self.assertTrue(bng.getUiState()['connected'])

        resync_controls = len(sender.messages('control'))
        bng.resync()
        sync_start = len(sender.messages('sync'))
        sender.run(60)

        controls_after_resync = sender.messages('control')[resync_controls:]
        self.assertTrue(bng.getUiState()['liveSync'])
        self.assertIn('realtime_stopped', controls_after_resync)
        self.assertIn('realtime_started', controls_after_resync)
        self.assertGreater(len(sender.messages('sync')), sync_start)
        self.assertTrue(all(
            vehicle['vehicle_id'] in (10, 11)
            for syncs in sender.messages('sync')[sync_start:]
            for vehicle in syncs
        ))
        self.assertIn(10, [vehicle['vehicle_id'] for syncs in sender.messages('sync')[sync_start:] for vehicle in syncs])

    def test_bandwidth_stats_in_ui_state(self):
        sender, bng = self.start()

        bandwidth = bng.getUiState()['bandwidth']
        self.assertEqual(3, int(bandwidth['windowSeconds']))
        totalBps = float(bandwidth['totalBps'])
        self.assertGreater(totalBps, 0.0)
        vehicleRates = {int(vehicleId): float(bps) for vehicleId, bps in bandwidth['vehicles'].items()}
        self.assertIn(10, vehicleRates)
        self.assertGreater(vehicleRates[10], 0.0)
        # Per-vehicle rates are shares of the same 3s window, so their sum cannot exceed the total
        self.assertLessEqual(sum(vehicleRates.values()), totalBps)

    def test_ui_vehicle_groups(self):
        sender, bng = self.start()

        def groupOf(vehicleId):
            return vehicles_by_id(bng)[vehicleId]['group']

        self.assertEqual('user', groupOf(10))
        self.assertEqual('user', groupOf(11))
        sender.execute('harness.vehicles[11].isTraffic = "true"')
        self.assertEqual('traffic', groupOf(11))
        sender.execute('harness.vehicles[11].isTraffic = nil')
        self.assertEqual('user', groupOf(11))

        switches = bng.getUiState()['groupSwitches']
        self.assertTrue(switches['user'])
        self.assertFalse(switches['traffic'])

    def test_vehicle_selection_persists_per_level(self):
        sender, bng = self.start()

        bng.setVehicleSyncEnabled(10, False)
        saved = json.loads(sender.harness.readFile('/user/bnglink_prefs.json'))
        self.assertIn('mock_vehicle#0', saved['levels']['mock_level']['disabled'])

        sender.lua.globals().extensions.unload('BNGLink_BNGLink')
        sender.lua.globals().extensions.load('BNGLink_BNGLink')
        reloaded = sender.ext('BNGLink_BNGLink')
        vehicles = vehicles_by_id(reloaded)
        self.assertFalse(vehicles[10]['enabled'])
        self.assertTrue(vehicles[11]['enabled'])

        inits = len(sender.messages('init'))
        reloaded.initContent()
        sender.run(120)
        self.assertEqual([11], [init['vehicle_id'] for init in sender.messages('init')[inits:]])

        reloaded.setVehicleSyncEnabled(10, True)
        vehicles = vehicles_by_id(reloaded)
        self.assertTrue(vehicles[10]['enabled'])
        self.assertTrue(vehicles[11]['enabled'])
        reloaded.initContent()
        sender.run(120)
        self.assertEqual({10, 11}, {init['vehicle_id'] for init in sender.messages('init')[inits + 1:]})

    def test_group_switch_gates_traffic_sync(self):
        sender, bng = self.start()
        sender.execute('harness.vehicles[11].isTraffic = "true"')

        byId = vehicles_by_id(bng)
        self.assertEqual('traffic', byId[11]['group'])
        self.assertTrue(byId[11]['enabled'])
        self.assertFalse(byId[11]['active'])
        self.assertTrue(byId[10]['active'])

        inits = len(sender.messages('init'))
        bng.resync()
        sender.run(120)
        self.assertEqual([10], [init['vehicle_id'] for init in sender.messages('init')[inits:]])

        bng.setGroupSyncEnabled('traffic', True)
        inits = len(sender.messages('init'))
        bng.resync()
        sender.run(120)
        self.assertEqual([10, 11], [init['vehicle_id'] for init in sender.messages('init')[inits:]])

    def test_group_switch_persists_per_level(self):
        sender, bng = self.start()

        bng.setGroupSyncEnabled('traffic', True)
        bng.setGroupSyncEnabled('user', False)
        saved = json.loads(sender.harness.readFile('/user/bnglink_prefs.json'))
        self.assertEqual({'user': False, 'traffic': True}, saved['levels']['mock_level']['groups'])

        sender.lua.globals().extensions.unload('BNGLink_BNGLink')
        sender.lua.globals().extensions.load('BNGLink_BNGLink')
        reloaded = sender.ext('BNGLink_BNGLink')
        switches = reloaded.getUiState()['groupSwitches']
        self.assertFalse(switches['user'])
        self.assertTrue(switches['traffic'])

        reloaded.setGroupSyncEnabled('user', True)
        reloaded.setGroupSyncEnabled('traffic', False)
        saved = json.loads(sender.harness.readFile('/user/bnglink_prefs.json'))
        self.assertNotIn('mock_level', saved.get('levels', {}))

    def test_switch_all_toggles_every_vehicle(self):
        sender, bng = self.start()

        bng.setVehicleSyncEnabled(11, False)
        bng.setAllVehiclesSyncEnabled(True)
        vehicles = vehicles_by_id(bng)
        self.assertTrue(vehicles[10]['enabled'])
        self.assertTrue(vehicles[11]['enabled'])

        bng.setAllVehiclesSyncEnabled(False)
        saved = json.loads(sender.harness.readFile('/user/bnglink_prefs.json'))
        self.assertEqual({'mock_vehicle#0': True, 'mock_vehicle#1': True}, saved['levels']['mock_level']['disabled'])
        vehicles = vehicles_by_id(bng)
        self.assertFalse(vehicles[10]['active'])
        self.assertFalse(vehicles[11]['active'])

        bng.setAllVehiclesSyncEnabled(True)
        saved = json.loads(sender.harness.readFile('/user/bnglink_prefs.json'))
        self.assertNotIn('mock_level', saved.get('levels', {}))

    def test_failed_init_does_not_block_next_vehicle(self):
        sender = lua_sender.LuaSender()
        sender.receiver.failed_inits.add(10)
        sender.lua.globals().extensions.load('BNGLink_BNGLink')
        bng = sender.ext('BNGLink_BNGLink')

        bng.initContent()
        sender.run(60)

        ready_ids = [init['vehicle_id'] for init in sender.messages('init')]
        self.assertIn(11, ready_ids)
        bng.startRealtime()
        sender.run(2)
        self.assertTrue(all(
            vehicle['vehicle_id'] != 10
            for syncs in sender.messages('sync')
            for vehicle in syncs
        ))

    def test_realtime_bench_counts_sent_frames(self):
        sender, bng = self.start()
        realtime = sender.ext('BNGLink_Realtime')
        bng.startRealtime()
        realtime.resetBench()
        sender.run(10)

        bench = realtime.readBench()
        self.assertEqual(10, bench.frames)
        self.assertGreater(bench.bytesFrame, 0)
        self.assertEqual(10, bench.updateFrames)
        realtime.disableBench()

    def test_short_ack_is_ignored(self):
        sender, _ = self.start()
        sender.harness.push('BNGA')
        sender.run(1)

        self.assertEqual([], sender.errors())

    @staticmethod
    def _beacon(endpoint_id, name, port, version='1.1.0'):
        return 'BNGD' + json.dumps({
            'id': endpoint_id,
            'name': name,
            'version': version,
            'port': port,
        }, separators=(',', ':'))

    def test_discovered_endpoint_can_be_selected(self):
        sender = lua_sender.LuaSender()
        sender.lua.globals().extensions.load('BNGLink_BNGLink')
        bng = sender.ext('BNGLink_BNGLink')
        payload = self._beacon('abcd1234', 'Blender - Test', 6101)

        sender.harness.push(payload, '192.168.1.20:53000', 6002)
        sender.run(20)

        endpoints = list(bng.getUiState()['endpoints'].values())
        self.assertEqual(1, len(endpoints))
        endpoint = endpoints[0]
        self.assertEqual('abcd1234', endpoint['id'])
        self.assertEqual('Blender - Test', endpoint['name'])
        self.assertFalse(endpoint['versionMismatch'])
        self.assertTrue(bng.selectEndpoint('abcd1234'))
        connection = bng.getUiState()['connection']
        self.assertEqual('192.168.1.20', connection['receiverHost'])
        self.assertEqual(6101, connection['receiverPort'])

    def test_advanced_mode_persists(self):
        sender = lua_sender.LuaSender()
        sender.lua.globals().extensions.load('BNGLink_BNGLink')
        bng = sender.ext('BNGLink_BNGLink')

        bng.setAdvancedMode(True)
        sender.lua.globals().extensions.unload('BNGLink_BNGLink')
        sender.lua.globals().extensions.load('BNGLink_BNGLink')

        self.assertTrue(sender.ext('BNGLink_BNGLink').getUiState()['advancedMode'])

    def test_loopback_endpoint_does_not_flap_on_broadcast_echo(self):
        sender = lua_sender.LuaSender()
        sender.lua.globals().extensions.load('BNGLink_BNGLink')
        bng = sender.ext('BNGLink_BNGLink')
        payload = self._beacon('local123', 'Blender - Local', 6101)

        sender.harness.push(payload, '127.0.0.1:53000', 6002)
        sender.harness.push(payload, '192.168.1.20:53000', 6002)
        sender.run(20)

        endpoints = list(bng.getUiState()['endpoints'].values())
        self.assertEqual(1, len(endpoints))
        self.assertEqual('127.0.0.1', endpoints[0]['host'])

    def test_non_integer_discovery_port_is_ignored(self):
        sender = lua_sender.LuaSender()
        sender.lua.globals().extensions.load('BNGLink_BNGLink')
        bng = sender.ext('BNGLink_BNGLink')
        payload = self._beacon('badport1', 'Bad Port', 6101.5)

        sender.harness.push(payload, '127.0.0.1:53000', 6002)
        sender.run(20)

        self.assertEqual(0, len(list(bng.getUiState()['endpoints'].values())))

    def test_resync_while_live_preserves_realtime_when_auto_selecting_endpoint(self):
        sender, bng = self.start('{10}')
        bng.startRealtime()
        payload = self._beacon('auto1234', 'Blender - Auto', 6001)
        sender.harness.push(payload, '127.0.0.1:53000', 6002)
        sender.run(20)

        bng.resync()
        sender.run(60)

        self.assertTrue(bng.getUiState()['liveSync'])
        self.assertEqual('auto1234', bng.getUiState()['selectedEndpointId'])

    def cef_updates_over_two_seconds(self, smooth_dashboards):
        sender, bng = self.start('{10}')
        bng.startRealtime()
        bng.setSmoothDashboards(smooth_dashboards)
        self.assertEqual(smooth_dashboards, bng.getUiState()['smoothDashboards'])

        start = len(sender.messages('texture_update'))
        for frame in range(120):
            sender.execute(f'harness.versions.cef = {frame + 2}')
            sender.run(1)

        updates = sender.messages('texture_update')[start:]
        self.assertTrue(all(update['vehicle_id'] == 10 for update in updates))
        self.assertEqual([], sender.errors())
        return len(updates)

    def test_smooth_cef_dashboard_updates_at_24_hz(self):
        self.assertAlmostEqual(48, self.cef_updates_over_two_seconds(True), delta=1)

    def test_cef_dashboard_updates_at_plate_rate_by_default(self):
        self.assertAlmostEqual(8, self.cef_updates_over_two_seconds(False), delta=1)

    def test_unchanged_cef_dashboard_is_not_resent(self):
        sender, bng = self.start('{10}')
        bng.startRealtime()

        sender.execute('harness.versions.cef = 2')
        sender.run(20)
        start = len(sender.messages('texture_update'))
        sender.run(120)

        self.assertEqual(0, len(sender.messages('texture_update')) - start)
        self.assertEqual([], sender.errors())

    def test_spoofed_sender_ip_is_ignored_on_beamng_port(self):
        sender, bng = self.start('{10}')
        self.assertFalse(bng.getUiState()['connected'])
        sender.harness.push('pong', '192.0.2.99:6001', 6000)
        sender.run(2)
        self.assertFalse(bng.getUiState()['connected'])

    def test_datagrams_stay_within_mtu_limit(self):
        sender = lua_sender.LuaSender()
        max_wire = 0
        orig_handle = sender.receiver.handle

        def track(datagram):
            nonlocal max_wire
            max_wire = max(max_wire, len(datagram))
            orig_handle(datagram)

        sender.receiver.handle = track
        lua_sender.run_scenario(sender)
        self.assertGreater(max_wire, 0)
        self.assertLessEqual(max_wire, 1400)

    def test_incremental_damage_deltas_accumulate_in_ge(self):
        sender, bng = self.start('{10}')
        bng.startRealtime()
        sender.run(5)
        sender.execute(
            "extensions.BNGLink_BNGLink.damageCallback(10, {"
            "delta = true, brokenBeams = {{100, 101}}, switches = {}, hiddenProps = {}"
            "})"
        )
        sender.execute(
            "extensions.BNGLink_BNGLink.damageCallback(10, {"
            "delta = true, brokenBeams = {{101, 102}}, switches = {}, hiddenProps = {}"
            "})"
        )
        sender.run(2)
        latest = sender.messages('sync')[-1][0]
        self.assertEqual(2, len(latest['broken_beams']))
        sender.execute(
            "extensions.BNGLink_BNGLink.damageCallback(10, {"
            "delta = false, brokenBeams = {}, switches = {}, hiddenProps = {}"
            "})"
        )
        sender.run(2)
        cleared = sender.messages('sync')[-1][0]
        self.assertEqual(0, len(cleared['broken_beams']))

    def test_infer_vertex_offset_handles_unused_flexmesh_vertices(self):
        sender, _ = self.start('{10}')
        # Flexmesh has 10 vertices while the part only references global indices 5..7 (3 used, 7 unused)
        sender.execute('''
            local initGeo = extensions.BNGLink_InitGeometry
            local part = {
              globalMinIdx = 5,
              globalMaxIdx = 7,
            }
            local seen = {}
            local function findUpvalue(fn, target)
              if seen[fn] then return nil end
              seen[fn] = true
              local i = 1
              while true do
                local name, val = debug.getupvalue(fn, i)
                if not name then return nil end
                if name == target then return val end
                if type(val) == 'function' then
                  local nested = findUpvalue(val, target)
                  if nested then return nested end
                end
                i = i + 1
              end
            end
            local infer
            for _, v in pairs(initGeo) do
              if type(v) == 'function' then
                infer = findUpvalue(v, 'inferVertexOffset')
                if infer then break end
              end
            end
            assert(infer, 'inferVertexOffset not found')
            harness.inferredOffset = infer(part, 10)
        ''')
        self.assertEqual(5, sender.harness.inferredOffset)

    def test_sync_camera_toggle_streams_pose_and_dof(self):
        sender, bng = self.start('{10}')
        self.assertFalse(bng.getUiState()['syncCamera'])
        bng.startRealtime()
        sender.run(5)
        self.assertEqual([], sender.messages('camera'))

        bng.setSyncCamera(True)
        self.assertTrue(bng.getUiState()['syncCamera'])
        sender.run(3)
        cams = sender.messages('camera')
        self.assertGreater(len(cams), 0)
        cam = cams[-1]
        self.assertEqual((1.5, -4.0, 2.25), cam['pos'])
        for expected, actual in zip((0.0, 0.0, -0.38268343, 0.92387953), cam['quat']):
            self.assertAlmostEqual(expected, actual, places=5)
        self.assertAlmostEqual(55.0, cam['fov_deg'], places=5)
        self.assertFalse(cam['dof_enabled'])

        sender.execute('harness.dof.enabled = true')
        sender.run(2)
        cam_dof = sender.messages('camera')[-1]
        self.assertTrue(cam_dof['dof_enabled'])
        self.assertAlmostEqual(12.5, cam_dof['focus_dist'], places=5)
        self.assertAlmostEqual(2.8, cam_dof['fstop'], places=5)
        self.assertAlmostEqual(6.0, cam_dof['aperture_blades'], places=5)
        self.assertAlmostEqual(1.33, cam_dof['anamorphic'], places=2)

        # Zero currentFocusDistance falls back to maxRange
        sender.execute('harness.dof.currentFocusDistance = "0"')
        sender.run(2)
        self.assertAlmostEqual(20.0, sender.messages('camera')[-1]['focus_dist'], places=5)

        bng.setSyncCamera(False)
        count_before = len(sender.messages('camera'))
        sender.run(3)
        self.assertEqual(count_before, len(sender.messages('camera')))
        self.assertEqual([], sender.errors())

    def test_sync_camera_streams_with_zero_vehicles(self):
        sender, bng = self.start('{}')
        bng.setSyncCamera(True)
        bng.startRealtime()
        sender.run(5)
        self.assertGreater(len(sender.messages('camera')), 0)
        self.assertEqual([], sender.messages('sync'))
        self.assertEqual([], sender.errors())


if __name__ == '__main__':
    unittest.main()
