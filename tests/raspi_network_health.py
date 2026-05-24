#!/usr/bin/env python3
"""
Raspberry Pi network health validation for Jenkins.

This script:
1. SSHes into Raspberry Pi.
2. Runs network commands such as ifconfig and ip.
3. Captures baseline counters.
4. Waits for a sample interval.
5. Captures final counters.
6. Validates that RX error counters do not increase beyond allowed thresholds.
7. Generates JUnit XML, JSON, HTML, and raw command logs.

Example:
python tests/raspi_network_health.py --host 192.168.1.2 --user pi --key ~/.ssh/jenkins_raspi_rsa --interface eth0
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import socket
import sys
import time
import traceback
import xml.etree.ElementTree as ET
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Tuple, Optional, List

import paramiko


@dataclass
class InterfaceCounters:
    interface: str
    rx_packets: int = 0
    rx_errors: int = 0
    rx_dropped: int = 0
    rx_overruns: int = 0
    rx_frame: int = 0
    tx_packets: int = 0
    tx_errors: int = 0
    tx_dropped: int = 0
    flags: str = ""
    mtu: Optional[int] = None
    is_up: bool = False
    is_running: bool = False


@dataclass
class CheckResult:
    name: str
    passed: bool
    details: str


def run_ssh_command(client: paramiko.SSHClient, command: str, timeout: int = 30) -> Tuple[int, str, str]:
    stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
    rc = stdout.channel.recv_exit_status()
    out = stdout.read().decode("utf-8", errors="replace")
    err = stderr.read().decode("utf-8", errors="replace")
    return rc, out, err


def connect_ssh(host: str, user: str, key_path: str, port: int, timeout: int = 20) -> paramiko.SSHClient:
    if not Path(key_path).exists():
        raise FileNotFoundError(f"SSH private key file not found: {key_path}")

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    # Try RSA/ECDSA/Ed25519 via Paramiko's automatic key loader.
    client.connect(
        hostname=host,
        port=port,
        username=user,
        key_filename=key_path,
        timeout=timeout,
        banner_timeout=timeout,
        auth_timeout=timeout,
        look_for_keys=False,
        allow_agent=False,
    )
    return client


def get_ifconfig(client: paramiko.SSHClient) -> str:
    # Try common paths because non-interactive SSH sessions may not include /sbin in PATH.
    command = "ifconfig -a 2>/dev/null || /sbin/ifconfig -a 2>/dev/null || ip -s link"
    rc, out, err = run_ssh_command(client, command)
    if rc != 0 and not out.strip():
        raise RuntimeError(f"Unable to run ifconfig/ip command. rc={rc}, stderr={err}")
    return out


def get_ip_link(client: paramiko.SSHClient, interface: str) -> str:
    command = f"ip -s link show {shell_quote(interface)}"
    rc, out, err = run_ssh_command(client, command)
    if rc != 0:
        return f"Command failed: {command}\nrc={rc}\nstderr={err}\nstdout={out}"
    return out


def shell_quote(value: str) -> str:
    # Simple POSIX-safe single quote escaping for interface names.
    return "'" + value.replace("'", "'\"'\"'") + "'"


def extract_interface_block(ifconfig_output: str, interface: str) -> str:
    lines = ifconfig_output.splitlines()
    blocks: Dict[str, List[str]] = {}
    current = None

    for line in lines:
        # Modern ifconfig: eth0: flags=...
        m = re.match(r"^([A-Za-z0-9_.:-]+):\s", line)
        # Old ifconfig: eth0      Link encap:Ethernet
        if not m:
            m = re.match(r"^([A-Za-z0-9_.:-]+)\s+Link\s", line)

        if m and not line.startswith(" "):
            current = m.group(1).rstrip(":")
            blocks[current] = [line]
        elif current:
            blocks[current].append(line)

    if interface in blocks:
        return "\n".join(blocks[interface])

    # fallback: find by textual occurrence
    pattern = re.compile(rf"(^|\n){re.escape(interface)}[:\s].*?(?=\n\S|\Z)", re.DOTALL)
    match = pattern.search(ifconfig_output)
    if match:
        return match.group(0).strip()

    raise ValueError(f"Interface '{interface}' not found in command output. Available interfaces: {', '.join(blocks.keys()) or 'unknown'}")


def parse_ifconfig_counters(ifconfig_output: str, interface: str) -> InterfaceCounters:
    block = extract_interface_block(ifconfig_output, interface)
    c = InterfaceCounters(interface=interface)

    first_line = block.splitlines()[0] if block.splitlines() else ""
    c.flags = first_line

    flags_match = re.search(r"flags=\d+<([^>]+)>", first_line)
    if flags_match:
        flags = {x.strip() for x in flags_match.group(1).split(",")}
        c.is_up = "UP" in flags
        c.is_running = "RUNNING" in flags
    else:
        # Old ifconfig format may contain UP/RUNNING directly in text.
        c.is_up = bool(re.search(r"\bUP\b", block))
        c.is_running = bool(re.search(r"\bRUNNING\b", block))

    mtu_match = re.search(r"\bmtu\s+(\d+)", first_line, re.IGNORECASE)
    if mtu_match:
        c.mtu = int(mtu_match.group(1))

    rx_packets_match = re.search(r"RX packets\s+(\d+)", block, re.IGNORECASE)
    if rx_packets_match:
        c.rx_packets = int(rx_packets_match.group(1))

    tx_packets_match = re.search(r"TX packets\s+(\d+)", block, re.IGNORECASE)
    if tx_packets_match:
        c.tx_packets = int(tx_packets_match.group(1))

    rx_err_match = re.search(
        r"RX errors\s+(\d+)\s+dropped\s+(\d+)\s+overruns\s+(\d+)\s+frame\s+(\d+)",
        block,
        re.IGNORECASE,
    )
    if rx_err_match:
        c.rx_errors = int(rx_err_match.group(1))
        c.rx_dropped = int(rx_err_match.group(2))
        c.rx_overruns = int(rx_err_match.group(3))
        c.rx_frame = int(rx_err_match.group(4))

    tx_err_match = re.search(
        r"TX errors\s+(\d+)\s+dropped\s+(\d+)",
        block,
        re.IGNORECASE,
    )
    if tx_err_match:
        c.tx_errors = int(tx_err_match.group(1))
        c.tx_dropped = int(tx_err_match.group(2))

    return c


def delta(before: InterfaceCounters, after: InterfaceCounters) -> Dict[str, int]:
    return {
        "rx_packets": after.rx_packets - before.rx_packets,
        "rx_errors": after.rx_errors - before.rx_errors,
        "rx_dropped": after.rx_dropped - before.rx_dropped,
        "rx_overruns": after.rx_overruns - before.rx_overruns,
        "rx_frame": after.rx_frame - before.rx_frame,
        "tx_packets": after.tx_packets - before.tx_packets,
        "tx_errors": after.tx_errors - before.tx_errors,
        "tx_dropped": after.tx_dropped - before.tx_dropped,
    }


def make_junit(results: List[CheckResult], output_path: Path) -> None:
    testsuite = ET.Element(
        "testsuite",
        {
            "name": "raspi_network_health",
            "tests": str(len(results)),
            "failures": str(sum(1 for r in results if not r.passed)),
            "errors": "0",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )

    for r in results:
        testcase = ET.SubElement(testsuite, "testcase", {"name": r.name, "classname": "RaspberryPiNetworkHealth"})
        if not r.passed:
            failure = ET.SubElement(testcase, "failure", {"message": r.details})
            failure.text = r.details
        system_out = ET.SubElement(testcase, "system-out")
        system_out.text = r.details

    tree = ET.ElementTree(testsuite)
    ET.indent(tree, space="  ")
    tree.write(output_path, encoding="utf-8", xml_declaration=True)


def make_html_report(
    output_path: Path,
    host: str,
    interface: str,
    before: Optional[InterfaceCounters],
    after: Optional[InterfaceCounters],
    deltas: Dict[str, int],
    results: List[CheckResult],
    raw_before: str,
    raw_after: str,
    ip_link_after: str,
) -> None:
    status = "PASS" if all(r.passed for r in results) else "FAIL"
    rows = ""
    for key, value in deltas.items():
        rows += f"<tr><td>{html.escape(key)}</td><td>{value}</td></tr>\n"

    check_rows = ""
    for r in results:
        result_text = "PASS" if r.passed else "FAIL"
        check_rows += (
            "<tr>"
            f"<td>{html.escape(r.name)}</td>"
            f"<td><strong>{result_text}</strong></td>"
            f"<td><pre>{html.escape(r.details)}</pre></td>"
            "</tr>\n"
        )

    before_json = html.escape(json.dumps(asdict(before), indent=2) if before else "{}")
    after_json = html.escape(json.dumps(asdict(after), indent=2) if after else "{}")

    content = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Raspberry Pi Network Health Report</title>
  <style>
    body {{ font-family: Arial, sans-serif; margin: 24px; }}
    h1, h2 {{ color: #222; }}
    table {{ border-collapse: collapse; width: 100%; margin-bottom: 24px; }}
    th, td {{ border: 1px solid #ccc; padding: 8px; text-align: left; vertical-align: top; }}
    th {{ background: #f2f2f2; }}
    pre {{ white-space: pre-wrap; word-break: break-word; background: #f8f8f8; padding: 10px; border: 1px solid #ddd; }}
    .status {{ padding: 12px; font-size: 20px; font-weight: bold; border: 1px solid #ccc; }}
  </style>
</head>
<body>
  <h1>Raspberry Pi Network Health Report</h1>
  <div class="status">Overall Status: {status}</div>

  <h2>Target</h2>
  <table>
    <tr><th>Host</th><td>{html.escape(host)}</td></tr>
    <tr><th>Interface</th><td>{html.escape(interface)}</td></tr>
    <tr><th>Generated At</th><td>{html.escape(datetime.now().isoformat(timespec="seconds"))}</td></tr>
  </table>

  <h2>Validation Results</h2>
  <table>
    <tr><th>Check</th><th>Status</th><th>Details</th></tr>
    {check_rows}
  </table>

  <h2>Counter Delta During Test Window</h2>
  <table>
    <tr><th>Counter</th><th>Delta</th></tr>
    {rows}
  </table>

  <h2>Parsed Counters Before</h2>
  <pre>{before_json}</pre>

  <h2>Parsed Counters After</h2>
  <pre>{after_json}</pre>

  <h2>Raw ifconfig Before</h2>
  <pre>{html.escape(raw_before)}</pre>

  <h2>Raw ifconfig After</h2>
  <pre>{html.escape(raw_after)}</pre>

  <h2>ip -s link After</h2>
  <pre>{html.escape(ip_link_after)}</pre>
</body>
</html>
"""
    output_path.write_text(content, encoding="utf-8")


def add_check(results: List[CheckResult], name: str, condition: bool, details: str) -> None:
    results.append(CheckResult(name=name, passed=condition, details=details))


def main() -> int:
    parser = argparse.ArgumentParser(description="Raspberry Pi network health test for Jenkins")
    parser.add_argument("--host", required=True, help="Raspberry Pi IP or hostname")
    parser.add_argument("--user", required=True, help="SSH username")
    parser.add_argument("--key", required=True, help="SSH private key path")
    parser.add_argument("--port", type=int, default=22, help="SSH port")
    parser.add_argument("--interface", default="eth0", help="Interface to validate")
    parser.add_argument("--sample-seconds", type=int, default=5, help="Seconds between before/after counter capture")
    parser.add_argument("--rx-errors-max-delta", type=int, default=0)
    parser.add_argument("--rx-dropped-max-delta", type=int, default=0)
    parser.add_argument("--rx-overruns-max-delta", type=int, default=0)
    parser.add_argument("--rx-frame-max-delta", type=int, default=0)
    parser.add_argument("--reports-dir", default="reports", help="Output reports directory")
    args = parser.parse_args()

    reports_dir = Path(args.reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)

    results: List[CheckResult] = []
    before = None
    after = None
    deltas: Dict[str, int] = {}
    raw_before = ""
    raw_after = ""
    ip_link_after = ""

    junit_path = reports_dir / "junit_raspi_network_health.xml"
    json_path = reports_dir / "raspi_network_health.json"
    html_path = reports_dir / "raspi_network_health_report.html"

    try:
        socket.create_connection((args.host, args.port), timeout=10).close()
        add_check(results, "ssh_port_reachable", True, f"TCP port {args.port} reachable on {args.host}")

        client = connect_ssh(args.host, args.user, args.key, args.port)
        add_check(results, "ssh_login", True, f"SSH login successful for {args.user}@{args.host}")

        rc, hostname, hostname_err = run_ssh_command(client, "hostname")
        add_check(results, "hostname_command", rc == 0, f"rc={rc}\nstdout={hostname}\nstderr={hostname_err}")

        rc, uname, uname_err = run_ssh_command(client, "uname -a")
        add_check(results, "uname_command", rc == 0, f"rc={rc}\nstdout={uname}\nstderr={uname_err}")

        raw_before = get_ifconfig(client)
        (reports_dir / "ifconfig_before.txt").write_text(raw_before, encoding="utf-8")
        before = parse_ifconfig_counters(raw_before, args.interface)
        add_check(results, "interface_found_before", True, f"Interface {args.interface} found before sample")

        time.sleep(max(args.sample_seconds, 0))

        raw_after = get_ifconfig(client)
        (reports_dir / "ifconfig_after.txt").write_text(raw_after, encoding="utf-8")
        after = parse_ifconfig_counters(raw_after, args.interface)
        add_check(results, "interface_found_after", True, f"Interface {args.interface} found after sample")

        ip_link_after = get_ip_link(client, args.interface)
        (reports_dir / "ip_link_after.txt").write_text(ip_link_after, encoding="utf-8")

        deltas = delta(before, after)

        add_check(
            results,
            "interface_is_up",
            after.is_up,
            f"Interface {args.interface} UP status after sample: {after.is_up}. Flags: {after.flags}",
        )

        add_check(
            results,
            "interface_is_running",
            after.is_running,
            f"Interface {args.interface} RUNNING status after sample: {after.is_running}. Flags: {after.flags}",
        )

        add_check(
            results,
            "rx_errors_delta",
            deltas["rx_errors"] <= args.rx_errors_max_delta,
            f"RX errors delta={deltas['rx_errors']}, allowed={args.rx_errors_max_delta}. before={before.rx_errors}, after={after.rx_errors}",
        )

        add_check(
            results,
            "rx_dropped_delta",
            deltas["rx_dropped"] <= args.rx_dropped_max_delta,
            f"RX dropped delta={deltas['rx_dropped']}, allowed={args.rx_dropped_max_delta}. before={before.rx_dropped}, after={after.rx_dropped}",
        )

        add_check(
            results,
            "rx_overruns_delta",
            deltas["rx_overruns"] <= args.rx_overruns_max_delta,
            f"RX overruns delta={deltas['rx_overruns']}, allowed={args.rx_overruns_max_delta}. before={before.rx_overruns}, after={after.rx_overruns}",
        )

        add_check(
            results,
            "rx_frame_delta",
            deltas["rx_frame"] <= args.rx_frame_max_delta,
            f"RX frame delta={deltas['rx_frame']}, allowed={args.rx_frame_max_delta}. before={before.rx_frame}, after={after.rx_frame}",
        )

        client.close()

    except Exception as exc:
        add_check(results, "test_execution_exception", False, f"{type(exc).__name__}: {exc}\n\n{traceback.format_exc()}")

    summary = {
        "host": args.host,
        "interface": args.interface,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "before": asdict(before) if before else None,
        "after": asdict(after) if after else None,
        "delta": deltas,
        "results": [asdict(r) for r in results],
        "overall_status": "PASS" if all(r.passed for r in results) else "FAIL",
    }

    json_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    make_junit(results, junit_path)
    make_html_report(
        html_path,
        args.host,
        args.interface,
        before,
        after,
        deltas,
        results,
        raw_before,
        raw_after,
        ip_link_after,
    )

    print(json.dumps(summary, indent=2))

    if all(r.passed for r in results):
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
