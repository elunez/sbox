"""sbox 优化项的隔离回归测试：仅使用临时目录与命令桩，不触碰真实系统。"""
import json
import os
from pathlib import Path
import shlex
import tempfile
import unittest

from test_sbox import SOURCE, bash
from test_sbox_protocols import nodes


class HardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root / "state.json"
        self.config = self.root / "config.json"
        self.env = dict(
            os.environ,
            STATE_DIR=str(self.root),
            STATE_FILE=str(self.state),
            CONFIG_DIR=str(self.root),
            CONFIG_FILE=str(self.config),
            BACKUP_DIR=str(self.root / "backups"),
            OUTBOUND_HEALTH_RUNTIME_DIR=str(self.root / "runtime"),
        )

    def test_rate_limit_high_port_uses_valid_u16_pref_and_handle(self):
        log_file = self.root / "tc.log"
        node = {
            "port": 8443,
            "traffic": {"rate_limit": {"enabled": True, "upload": "1Gbps", "download": "10Mbps"}},
        }
        result = bash(
            f'''rate_limit_interface() {{ echo eth0; }}
tc() {{
  printf '%s\\n' "$*" >> {shlex.quote(str(log_file))}
  return 0
}}
rate_limit_install_port {shlex.quote(json.dumps(node))}''',
            self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = log_file.read_text().splitlines()
        filter_replaces = [line for line in lines if line.startswith("filter replace ")]
        self.assertEqual(len(filter_replaces), 8)
        for line in filter_replaces:
            tokens = line.split()
            pref = int(tokens[tokens.index("pref") + 1])
            handle = int(tokens[tokens.index("handle") + 1])
            self.assertLessEqual(pref, 65535)
            self.assertGreaterEqual(pref, 1)
            self.assertIn(handle, (8443 * 4 + 1, 8443 * 4 + 2))
        action_lines = [line for line in lines if line.startswith("actions replace ")]
        self.assertEqual(len(action_lines), 2)
        up_burst = int(action_lines[0].split()[action_lines[0].split().index("burst") + 1])
        down_burst = int(action_lines[1].split()[action_lines[1].split().index("burst") + 1])
        self.assertGreater(up_burst, 65536)
        self.assertEqual(down_burst, 65536)

        # 验证 filter 安装失败时会发出告警而不是静默成功
        fail_result = bash(
            f'''rate_limit_interface() {{ echo eth0; }}
tc() {{
  [[ "$1" == "filter" && "$2" == "replace" ]] && return 1
  return 0
}}
rate_limit_install_port {shlex.quote(json.dumps(node))}''',
            self.env,
        )
        self.assertEqual(fail_result.returncode, 0)
        self.assertIn("限速过滤规则加载失败", fail_result.stderr)

    def test_outbound_health_config_ready_supports_shadowsocks_shadowtls(self):
        combo_inbound = next(item for item in nodes() if item["protocol"] == "shadowsocks-shadowtls")
        combo_outbound = {
            "type": "shadowsocks-shadowtls",
            "server": "edge.example.com",
            "port": 443,
            "method": "2022-blake3-aes-128-gcm",
            "password": "AAAAAAAAAAAAAAAAAAAAAA==",
            "tcp_fast_open": False,
            "shadowtls": {
                "version": 3,
                "password": "st-outbound-password",
                "server_name": "www.microsoft.com",
                "strict_mode": True,
            },
        }
        combo_backup = dict(combo_outbound, server="backup.example.com", port=8443)
        combo_inbound["outbound"] = combo_outbound
        combo_inbound["backup_outbounds"] = [combo_backup, {"type": "direct"}]
        self.state.write_text(json.dumps({"version": 3, "nodes": [combo_inbound]}))

        for version in ("1.11.4", "1.14.3"):
            with self.subTest(version=version):
                result = bash(
                    f'''sing-box() {{ echo 'sing-box version {version}'; }}
generate_config_from_state {shlex.quote(str(self.config))}
outbound_health_config_ready''',
                    self.env,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_protocol_firewall_proto_and_post_save_cleanup(self):
        result = bash(
            '''for p in anytls trojan vless-reality http hysteria2 shadowsocks shadowsocks-shadowtls socks5; do
  printf '%s=%s\\n' "$p" "$(protocol_firewall_proto "$p")"
done''',
            self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        mapping = dict(line.split("=", 1) for line in result.stdout.splitlines())
        self.assertEqual(mapping["anytls"], "tcp")
        self.assertEqual(mapping["trojan"], "tcp")
        self.assertEqual(mapping["vless-reality"], "tcp")
        self.assertEqual(mapping["http"], "tcp")
        self.assertEqual(mapping["hysteria2"], "udp")
        self.assertEqual(mapping["shadowsocks"], "both")
        self.assertEqual(mapping["shadowsocks-shadowtls"], "both")
        self.assertEqual(mapping["socks5"], "both")

        # edit_node_wizard 证书取消时不得提前删除旧端口的流量和防火墙规则
        sample = nodes()[0]
        self.state.write_text(json.dumps({"version": 3, "nodes": [sample]}))
        events = self.root / "events.log"
        cancel_res = bash(
            f'''collect_node_json() {{
  printf -v "$2" '%s' {shlex.quote(json.dumps(dict(sample, port=9443)))}
}}
assert_port_available() {{ return 0; }}
ensure_node_certificate() {{ return 1; }}
traffic_remove_port() {{ echo "traffic_remove $1" >> {shlex.quote(str(events))}; }}
firewall_remove_port() {{ echo "fw_remove $1 $2" >> {shlex.quote(str(events))}; }}
save_nodes_json() {{ echo "save" >> {shlex.quote(str(events))}; }}
edit_node_wizard 0''',
            self.env,
        )
        self.assertEqual(cancel_res.returncode, 0, cancel_res.stderr)
        self.assertFalse(events.exists())

        # 证书通过并保存成功后才按顺序先 save 再清理旧端口
        ok_res = bash(
            f'''collect_node_json() {{
  printf -v "$2" '%s' {shlex.quote(json.dumps(dict(sample, port=9443)))}
}}
assert_port_available() {{ return 0; }}
ensure_node_certificate() {{ return 0; }}
traffic_remove_port() {{ echo "traffic_remove $1" >> {shlex.quote(str(events))}; }}
firewall_remove_port() {{ echo "fw_remove $1 $2" >> {shlex.quote(str(events))}; }}
save_nodes_json() {{ echo "save" >> {shlex.quote(str(events))}; }}
edit_node_wizard 0''',
            self.env,
        )
        self.assertEqual(ok_res.returncode, 0, ok_res.stderr)
        self.assertEqual(
            events.read_text().splitlines(),
            ["save", f"traffic_remove {sample['port']}", f"fw_remove {sample['port']} tcp"],
        )

    def test_http_tls_default_choice_preserves_tls_mode(self):
        old_http_tls = {
            "name": "https-node",
            "protocol": "http",
            "domain": "proxy.example.com",
            "port": 8443,
            "username": "u1",
            "password": "p1",
            "tls": True,
            "dns": {"mode": "system"},
            "outbound": {"type": "direct"},
            "backup_outbounds": [],
            "traffic": {"enabled": True, "billing_mode": "single", "monthly_limit": "unlimited", "reset_day": 1},
        }
        result = bash(
            f'''NON_INTERACTIVE=1
PROTOCOL=http
collect_node_json {shlex.quote(json.dumps(old_http_tls))} created
printf '%s\\n' "$created"''',
            self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        created = json.loads(result.stdout.splitlines()[-1])
        self.assertTrue(created["tls"])

    def test_generate_reality_keypair_fails_without_fake_keys(self):
        result = bash(
            '''command() {
  if [[ "$1" == "-v" && ( "$2" == "sing-box" || "$2" == "python3" ) ]]; then
    return 1
  fi
  builtin command "$@"
}
generate_reality_keypair''',
            self.env,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "")
        self.assertIn("无法生成有效的 REALITY X25519 密钥对", result.stderr)

    def test_install_singbox_binary_accepts_v2_as_installed(self):
        result = bash(
            '''sing-box() { echo 'sing-box version 2.0.0'; }
ensure_service_file() { echo ENSURED; }
curl() { echo UNEXPECTED_CURL >&2; return 99; }
install_singbox_binary''',
            self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("已安装 sing-box v2.0.0", result.stdout)
        self.assertIn("ENSURED", result.stdout)

    def test_print_node_list_batches_nft_counters_and_handles_empty_reset_day(self):
        nft_calls = self.root / "nft.log"
        sample_nodes = [
            {
                "name": "单向节点",
                "protocol": "anytls",
                "domain": "a.example.com",
                "port": 443,
                "traffic": {
                    "billing_mode": "single",
                    "monthly_limit": "100GB",
                    "reset_day": None,
                    "rate_limit": {"enabled": False, "upload": None, "download": None},
                },
            },
            {
                "name": "双向节点",
                "protocol": "shadowsocks",
                "domain": "b.example.com",
                "port": 8388,
                "traffic": {
                    "billing_mode": "double",
                    "monthly_limit": "unlimited",
                    "reset_day": 15,
                    "rate_limit": {"enabled": True, "upload": "50Mbps", "download": "100Mbps"},
                },
            },
        ]
        nft_payload = json.dumps(
            {
                "nftables": [
                    {"counter": {"family": "inet", "table": "sing_box_traffic", "name": "node_443_in", "bytes": 5242880}},
                    {"counter": {"family": "inet", "table": "sing_box_traffic", "name": "node_443_out", "bytes": 1073741824}},
                    {"counter": {"family": "inet", "table": "sing_box_traffic", "name": "node_8388_in", "bytes": 1048576}},
                    {"counter": {"family": "inet", "table": "sing_box_traffic", "name": "node_8388_out", "bytes": 2097152}},
                ]
            }
        )
        result = bash(
            f'''nft() {{
  echo "$*" >> {shlex.quote(str(nft_calls))}
  printf '%s\\n' {shlex.quote(nft_payload)}
}}
print_node_list {shlex.quote(json.dumps(sample_nodes))}''',
            self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(nft_calls.read_text().splitlines()), 1)
        self.assertIn("1.00 GB", result.stdout)
        self.assertIn("3.00 MB", result.stdout)
        self.assertIn("15日", result.stdout)
        self.assertIn("无", result.stdout)

    def test_backup_config_rotates_to_20_files(self):
        self.config.write_text('{"log":{}}\n')
        result = bash(
            '''for i in $(seq 1 23); do
  backup_config >/dev/null
done''',
            self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        backups = list((self.root / "backups").glob("config.*"))
        self.assertEqual(len(backups), 20)

    def test_ensure_node_certificate_reissues_when_local_le_cert_expired(self):
        domain = "expired.example.com"
        # 用函数内部拦截，验证 copy_certificate 失败时会继续调用 issue_certificate 而非中断
        node = {"protocol": "anytls", "domain": domain}
        live_dir = self.root / "le-live" / domain
        live_dir.mkdir(parents=True)
        (live_dir / "fullchain.pem").write_text("expired")
        (live_dir / "privkey.pem").write_text("expired")
        fn_start = SOURCE.index("ensure_node_certificate() {")
        fn_end = SOURCE.index("\nservice_group()", fn_start)
        patched_fn = SOURCE[fn_start:fn_end].replace("/etc/letsencrypt/live", str(self.root / "le-live"))
        result = bash(
            patched_fn
            + f'''
NON_INTERACTIVE=1
CERT_MODE=standalone
copy_certificate() {{ return 1; }}
issue_certificate() {{ echo "REISSUED $1 $3"; return 0; }}
ensure_node_certificate {shlex.quote(json.dumps(node))}''',
            self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"REISSUED {domain} standalone", result.stdout)

    def test_main_initializes_openrc_for_cli_subcommands(self):
        calls = self.root / "openrc.log"
        result = bash(
            f'''require_root() {{ :; }}
command() {{
  if [[ "$1" == "-v" && "$2" == "systemctl" ]]; then return 1; fi
  if [[ "$1" == "-v" && "$2" == "rc-service" ]]; then return 0; fi
  builtin command "$@"
}}
rc-service() {{
  echo "rc-service $*" >> {shlex.quote(str(calls))}
  return 0
}}
main stop''',
            self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rc-service sing-box stop", calls.read_text())


if __name__ == "__main__":
    unittest.main()
