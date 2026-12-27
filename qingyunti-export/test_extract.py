import unittest
from unittest.mock import MagicMock, call, patch
import subprocess
import json

import extract as exporter
from extract import find_pid, main, parse_config, portable_config
from utils.clash_config import RUNTIME_FIELDS


class ExportTests(unittest.TestCase):
    def test_auto_detects_only_a_unique_process(self):
        with patch('extract.subprocess.run') as run:
            run.return_value.stdout = '1234\n'
            self.assertEqual(find_pid(), 1234)
            for output in ('', '1234\n5678\n'):
                run.return_value.stdout = output
                with self.assertRaises(RuntimeError):
                    find_pid()
            run.side_effect = subprocess.TimeoutExpired('powershell.exe', 15)
            with self.assertRaises(subprocess.TimeoutExpired):
                find_pid()

    def test_json_config_can_be_recovered_without_null_delimiters(self):
        config = {'proxies': [{'name': 'test', 'server': 'node.example.invalid', 'type': 'vless'}],
                  'dns': {'nameserver': ['system']}, 'rules': ['MATCH,DIRECT']}
        for prefix in (b'prefix bytes', b'\xff' + '前缀'.encode('utf-8')):
            with self.subTest(prefix=prefix):
                raw = prefix + json.dumps(config).encode() + b'\xfftrailing bytes'
                self.assertEqual(exporter.config_candidates(raw), [config])
        self.assertEqual(exporter.config_candidates(b'not a config'), [])

    def test_dart_yaml_uses_exact_byte_length_not_heap_padding(self):
        config = {'mixed-port': 7892, 'dns': {'nameserver': ['system']},
                  'proxies': [{'name': '测试节点', 'server': 'node.example.invalid', 'type': 'vless'}],
                  'rules': ['MATCH,测试节点']}
        payload = exporter.yaml.safe_dump(config, allow_unicode=True, sort_keys=False).rstrip('\n').encode('utf-8')
        header = (len(payload) << 1).to_bytes(8, 'little')
        for suffix in (b'AB\x15\x03\0', b'AB\0'):
            with self.subTest(suffix=suffix):
                self.assertEqual(exporter.config_candidates(b'prefix\0' + header + payload + suffix), [config])
        for length in ((len(payload) << 1) | 1, (len(payload) + 4096) << 1, 0):
            with self.subTest(length=length):
                raw = b'prefix\0' + length.to_bytes(8, 'little') + payload + b'AB\x15\x03\0'
                self.assertEqual(exporter.config_candidates(raw), [])

    def test_core_config_is_preferred_and_hosts_use_core_pid(self):
        config = {'proxies': [{'name': 'test', 'server': 'node.example.invalid', 'type': 'vless'}]}
        with patch('extract.read_config', return_value=config) as read, \
                patch('extract.find_parent_pid') as parent, \
                patch('extract.active_server_hosts', return_value={}) as hosts:
            result = exporter.extract(1234)
        read.assert_called_once_with(1234, exporter.APEX_CORE)
        parent.assert_not_called()
        hosts.assert_called_once_with(1234, config['proxies'])
        self.assertEqual(result['proxies'], config['proxies'])

    def test_falls_back_only_to_the_core_parent_without_reassigning_core_pid(self):
        config = {'proxies': [{'name': 'test', 'server': 'node.example.invalid', 'type': 'vless'}]}
        for source in (config, None):
            with self.subTest(found=source is not None), \
                    patch('extract.read_config', side_effect=[None, source]) as read, \
                    patch('extract.find_parent_pid', return_value=5678) as parent, \
                    patch('extract.active_server_hosts', return_value={}) as hosts:
                if source is None:
                    with self.assertRaisesRegex(RuntimeError, 'No complete config found'):
                        exporter.extract(1234)
                    hosts.assert_not_called()
                else:
                    self.assertEqual(exporter.extract(1234)['proxies'], config['proxies'])
                    hosts.assert_called_once_with(1234, config['proxies'])
            self.assertEqual(read.call_args_list, [call(1234, exporter.APEX_CORE),
                                                  call(5678, exporter.APEX_CORE.with_name('Apex.exe'))])
            parent.assert_called_once_with(1234)

    def test_invalid_core_identity_does_not_trigger_parent_fallback(self):
        with patch('extract.read_config', side_effect=RuntimeError('PID does not belong')) as read, \
                patch('extract.find_parent_pid') as parent:
            with self.assertRaisesRegex(RuntimeError, 'PID does not belong'):
                exporter.extract(1234)
        read.assert_called_once_with(1234, exporter.APEX_CORE)
        parent.assert_not_called()

    def test_parent_pid_is_queried_by_core_pid_and_must_be_valid(self):
        with patch('extract.subprocess.run') as run:
            run.return_value.stdout = '5678\n'
            self.assertEqual(exporter.find_parent_pid(1234), 5678)
            self.assertIn('ProcessId = 1234', run.call_args.args[0][-1])
            self.assertIn('ParentProcessId', run.call_args.args[0][-1])
            self.assertEqual(run.call_args.kwargs['timeout'], 15)
            self.assertTrue(run.call_args.kwargs['check'])
            for output in ('', '0', '-1', '123\n456', 'not-a-pid'):
                run.return_value.stdout = output
                with self.subTest(output=output), self.assertRaises(RuntimeError):
                    exporter.find_parent_pid(1234)

    def test_foreign_executable_is_rejected_before_reading_memory(self):
        for expected in (exporter.APEX_CORE, exporter.APEX_CORE.with_name('Apex.exe')):
            kernel = MagicMock()
            kernel.OpenProcess.return_value = 99
            def image_name(handle, flags, path, length):
                path.value = str(expected.with_name('unrelated.exe'))
                return 1
            kernel.QueryFullProcessImageNameW.side_effect = image_name
            with self.subTest(expected=expected.name), \
                    patch('extract.c.WinDLL', return_value=kernel, create=True):
                with self.assertRaisesRegex(RuntimeError, 'PID does not belong'):
                    exporter.read_config(1234, expected)
            kernel.VirtualQueryEx.assert_not_called()
            kernel.ReadProcessMemory.assert_not_called()
            kernel.CloseHandle.assert_called_once_with(99)

    def test_scan_closes_read_only_handle_when_parsing_fails(self):
        kernel = MagicMock()
        kernel.OpenProcess.return_value = 99
        def image_name(handle, flags, path, length):
            path.value = str(exporter.APEX_CORE)
            return 1
        def region(handle, address, output, size):
            info = output._obj
            info.base, info.size, info.state, info.protect, info.kind = 4096, 64, 0x1000, 4, 0x20000
            return 1
        kernel.QueryFullProcessImageNameW.side_effect = image_name
        kernel.VirtualQueryEx.side_effect = region
        kernel.ReadProcessMemory.return_value = 1
        with patch('extract.c.WinDLL', return_value=kernel, create=True), \
                patch('extract.config_candidates', side_effect=ValueError('invalid candidate')):
            with self.assertRaisesRegex(ValueError, 'invalid candidate'):
                exporter.read_config(1234, exporter.APEX_CORE)
        kernel.OpenProcess.assert_called_once_with(0x410, False, 1234)
        kernel.CloseHandle.assert_called_once_with(99)

    def test_stdout_mode_does_not_write_a_file(self):
        config = {'proxies': [{'name': 'test', 'server': 'example.com', 'type': 'vless'}]}
        with patch('extract.sys.argv', ['extract.py', '--stdout']), \
                patch('extract.find_pid', return_value=1234), \
                patch('extract.extract', return_value=config) as extract, \
                patch('extract.qingyunti_geodata', return_value=config) as geodata, \
                patch('extract.Path.write_text') as write, \
                patch('extract.sys.stdout') as output:
            main()
        extract.assert_called_once_with(1234)
        geodata.assert_called_once_with(config, pid=1234)
        write.assert_not_called()
        self.assertIn('proxies:', output.write.call_args.args[0])

    def test_rejects_incomplete_or_unrelated_data(self):
        for raw in [b"\xff", b"proxies: []", b"hello", b'{"proxies":[{"name":"test"}]}']:
            self.assertIsNone(parse_config(raw))

    def test_parses_json_and_yaml(self):
        expected = {"proxies": [{"name": "test", "type": "vless", "server": "example.com"}]}
        self.assertEqual(parse_config(b'proxies: [{name: test, type: vless, server: example.com}]'), expected)
        self.assertEqual(parse_config(b'{"proxies":[{"name":"test","type":"vless","server":"example.com"}]}'), expected)

    def test_exports_live_server_hosts_without_changing_tls_or_credentials(self):
        proxies = [
            {"name": "HK", "server": "nodes.example.invalid", "port": 10001, "type": "vless", "uuid": "test-id", "servername": "tls.example.invalid"},
            {"name": "JP", "server": "nodes.example.invalid", "port": 10002, "type": "vless"},
        ]
        config = {"proxies": proxies, "hosts": {"other.example.invalid": "192.0.2.9"},
                  "dns": {"proxy-server-nameserver": ["https://private.example.invalid/dns-query"]}}
        connections = [{"RemoteAddress": "192.0.2.1", "RemotePort": 10002},
                       {"RemoteAddress": "192.0.2.2", "RemotePort": 443}]
        with patch('extract.subprocess.run', return_value=subprocess.CompletedProcess([], 0, json.dumps(connections))) as run:
            hosts = exporter.active_server_hosts(1234, proxies)
        result = portable_config(config, hosts)
        self.assertEqual(result["hosts"], {"other.example.invalid": "192.0.2.9", "nodes.example.invalid": ["192.0.2.1"]})
        self.assertEqual(result["proxies"], proxies)
        self.assertEqual(config["hosts"], {"other.example.invalid": "192.0.2.9"})
        self.assertEqual(result["dns"]["proxy-server-nameserver"], config["dns"]["proxy-server-nameserver"])
        self.assertIn('1234', run.call_args.args[0][-1])
        self.assertEqual(run.call_args.kwargs['timeout'], 15)
        self.assertTrue(run.call_args.kwargs['check'])

    def test_rejects_missing_ambiguous_and_invalid_live_connections(self):
        proxies = [{"name": "HK", "server": "nodes.example.invalid", "port": 10001}]
        for connections in ([], [{"RemoteAddress": "192.0.2.1", "RemotePort": 443}],
                            [{"RemoteAddress": "not-an-ip", "RemotePort": 10001}], {}):
            with self.subTest(connections=connections), \
                    patch('extract.subprocess.run', return_value=subprocess.CompletedProcess([], 0, json.dumps(connections))):
                with self.assertRaises(RuntimeError):
                    exporter.active_server_hosts(1234, proxies)
        ambiguous = [*proxies, {"name": "JP", "server": "other.example.invalid", "port": 10001}]
        with patch('extract.subprocess.run', return_value=subprocess.CompletedProcess([], 0, '[{"RemoteAddress":"192.0.2.1","RemotePort":10001}]')):
            with self.assertRaises(RuntimeError):
                exporter.active_server_hosts(1234, ambiguous)
        with patch('extract.subprocess.run', return_value=subprocess.CompletedProcess([], 0, '[]')):
            self.assertEqual(exporter.active_server_hosts(1234, [{"server": "2001:db8::1", "port": 10001}]), {})

    def test_preserves_portable_tun_dns_and_sniffer_without_client_bindings(self):
        config = {'tun': {'enable': True, 'device': 'apex-tun', 'file-descriptor': 123,
                          'stack': 'mixed', 'auto-route': True, 'dns-hijack': ['any:53']},
                  'dns': {'enable': True, 'listen': '127.0.0.1:1053', 'enhanced-mode': 'fake-ip',
                          'nameserver': ['https://doh.pub/dns-query'],
                          'proxy-server-nameserver': ['https://223.5.5.5/dns-query']},
                  'sniffer': {'enable': True, 'sniff': {'TLS': {'ports': [443]}}},
                  'ipv6': True}
        result = portable_config(config, {'node.example.com': ['192.0.2.1']})
        self.assertEqual(result['tun'], {'enable': True, 'stack': 'mixed', 'auto-route': True,
                                         'dns-hijack': ['any:53']})
        self.assertNotIn('listen', result['dns'])
        self.assertTrue(result['dns']['use-hosts'])
        self.assertEqual(result['dns']['nameserver'], config['dns']['nameserver'])
        self.assertEqual(result['sniffer'], config['sniffer'])
        self.assertTrue(result['ipv6'])
        self.assertIn('device', config['tun'])
        self.assertIn('listen', config['dns'])

    def test_removes_runtime_fields_and_preserves_nodes_and_rules(self):
        config = {key: "runtime value" for key in RUNTIME_FIELDS}
        config.update({"dns": {"proxy-server-nameserver": ["https://example.com/dns-query"]},
                       "proxies": [{"name": "test", "type": "vless", "server": "example.com"}],
                       "rules": ["MATCH,DIRECT"]})
        result = portable_config(config)
        self.assertTrue(all(key not in result for key in RUNTIME_FIELDS))
        self.assertEqual(result["dns"]["proxy-server-nameserver"], config["dns"]["proxy-server-nameserver"])
        self.assertEqual(result["proxies"], config["proxies"])
        self.assertEqual(result["rules"], config["rules"])
        self.assertIn("secret", config)


if __name__ == "__main__":
    unittest.main()
