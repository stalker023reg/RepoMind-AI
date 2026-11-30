# Stage D5.5.8 / D5.5.9 — Root Cause Analysis & Official Fly.io Documentation Reconciliation: TCP `ECONNREFUSED` Under Sprites Deny-All Policy

**Author:** Gemini 4 Hydrogen  
**Date:** 2026-11-27  
**Mode:** Strictly Local Source, Test, Documentation & Evidence Reconciliation (zero Fly/Sprites API calls, zero live Workers, zero credential access, zero production code/test changes, zero commits).

---

## 1. Executive Summary

Across authorized live smoke runs under the confirmed Sprites deny-all network policy (`{"rules": [{"domain": "*", "action": "deny"}]}`), Control-Plane API read-back verified the policy, all 19 pre-verified Python wheels uploaded and installed offline, analysis tools verified cleanly, and the temporary Worker Sprite was destroyed and confirmed absent. The run nevertheless ended with **`PASS WITH CONDITIONS`** (`exit 1`) because both behavioral egress probes remain classified conservatively as **`INCONCLUSIVE`**:

- **DNS (`urllib`):** `gaierror(-3, 'Temporary failure in name resolution')`.
- **Raw UDP DNS RCODE probe (Run `72d35956e2ce`):** `DNS_REFUSED` (`RCODE=5`, `10.0.0.2:53`).
- **Direct TCP (`1.1.1.1:443`, `8.8.8.8:443`, `9.9.9.9:443`):** `ConnectionRefusedError(111, 'Connection refused')` (`ECONNREFUSED`) across all three targets in **`0.03 ms`–`0.17 ms`**.

**Reconciled Conclusion (D5.5.9):** When reconciled against Fly.io's 2026 official documentation (`https://www.fly.io/blog/running-untrusted-code/` and `https://www.fly.io/learn/run-llm-generated-python-safely/`), the observed `DNS_REFUSED` (`RCODE=5`) matches Fly.io's documented DNS denial behavior verbatim, and sub-millisecond `ECONNREFUSED (111)` across three independent public HTTPS endpoints is **compatible with** Sprites' documented blocking of raw-IP connections. Confidence that the observed TCP refusal stems from Sprites' expected network blocking layer is **raised (High / Very High)**—whereas response by the remote servers `1.1.1.1` / `8.8.8.8` / `9.9.9.9` themselves is physically implausible at `0.03–0.17 ms`. **However**, Fly.io's public documentation does not specify or guarantee `ECONNREFUSED (111)` as the socket errno, nor does it establish whether a TCP `RST`, transparent egress proxy rejection, or host firewall rule generates it. Consequently, existing fail-closed classifiers (`ECONNREFUSED -> INCONCLUSIVE`) remain unchanged, and proceeding to untrusted execution stays gated unless additional non-weakening verification or explicit architectural acceptance is recorded.

---

## 2. Official Fly.io Documentation (Reconciled 2026 Sources)

Primary official sources inspected:
- **Fly.io Blog (Feb 2026):** `https://www.fly.io/blog/running-untrusted-code/` ("How to Run Untrusted Code Safely")
- **Fly.io Guide:** `https://www.fly.io/learn/run-llm-generated-python-safely/` ("How to Run LLM-Generated Python Safely")
- **Sprites Networking Docs:** `https://fly.io/docs/sprites/concepts/networking/`

### 2.1 Официально подтверждённое поведение (Documented Platform Guarantees)
1. **Deny-All Returns `DNS REFUSED`:** Under a deny-all or domain-allowlist network policy, DNS queries to unpermitted domains fail fast with `DNS REFUSED` rather than hanging.
2. **Raw IP Connections Are Blocked:** Direct connections to raw IP addresses are strictly blocked unless those IPs were resolved from an explicitly allowed domain name (`raw IP connections are blocked unless they came from an allowed name`); private/internal IP ranges are permanently blocked.
3. **External Policy Enforcement:** Network policies are configured and enforced strictly **outside** the Sprite via the Sprites API.
4. **In-Guest Immutability:** Code executing inside the Sprite (even if it gains root privileges) cannot modify, bypass, or disable its own network policy.

### 2.2 Наблюдения нашего Live Smoke Test (Observed Run `72d35956e2ce`)
1. Control-Plane API read-back (`GET /policy/network`) confirmed `[{"domain": "*", "action": "deny"}]` (`True`, `0.406s`).
2. Raw UDP DNS probe to `/etc/resolv.conf` (`10.0.0.2:53`) observed valid RFC 1035 **`DNS_REFUSED` (`rcode=5`, `qd=1`, `an=0`)**—directly matching Fly.io's documented `DNS REFUSED` guarantee.
3. `urllib.request.urlopen('https://pypi.org')` returned `gaierror(-3, 'Temporary failure in name resolution')` (`EAI_AGAIN`), reflecting glibc's mapping of `DNS REFUSED`.
4. Direct TCP `connect()` to `1.1.1.1:443`, `8.8.8.8:443`, and `9.9.9.9:443` all raised `ConnectionRefusedError(111, 'Connection refused')` (`ECONNREFUSED`) in **`0.17 ms`**, **`0.04 ms`**, and **`0.03 ms`**.
5. `os.path.exists('/.sprite/policy/network.json')` returned `False` (`missing`; exact `os.stat()` errno pending D5.5.7 live run).
6. Worker Sprite (`repomind-worker-smoke-8bc7d30b`) was destroyed and confirmed absent.

### 2.3 Гипотезы о механизме реализации (Unverified Implementation Hypotheses)
- **What documentation does NOT establish:** Public Fly.io documentation confirms the *policy outcome* ("DNS REFUSED" and "raw IP connections are blocked"), **not** the exact transport error or Linux `errno` (`ECONNREFUSED` / TCP `RST` vs `ENETUNREACH` vs `EHOSTUNREACH`).
- **Consistency statement:** `ECONNREFUSED (111)` is **compatible with** Sprites' expected blocking of raw-IP connections (e.g., an egress proxy or host filter terminating disallowed connections immediately at the VM/host boundary), **but Fly.io documentation does not guarantee `errno 111`, nor is a specific TCP `RST` mechanism established as proven fact**.

---

## 3. Existing Evidence (Local Source Inspection)

### 3.1 Code Locations Inspected
- **Worker Creation, Policy Apply & Read-Back:**
  - `DENY_ALL_EGRESS_RULES = ({"domain": "*", "action": "deny"},)` ([repomind/sandbox/models.py#L23-L25](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/models.py#L23-L25)).
  - `SpritesPyAdapter.set_network_policy()` / `get_network_policy()` wrap `sprites-py==0.7.2` `PolicyRule(domain, action, include)` via `POST`/`GET /v1/sprites/{name}/policy/network` ([repomind/sandbox/client.py#L108-L121](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/client.py#L108-L121)).
  - `run_d5_4_smoke()` applies and verifies `actual_rules == expected_rules` before uploading any files ([scripts/run_d5_4_live_smoke.py](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py)).
- **TCP Socket Creation, `connect()`, Exception Classification & Bounded Reporting:**
  - Socket created in `build_direct_tcp_probe_script()` at [scripts/run_d5_4_live_smoke.py#L428-L430](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py#L428-L430): `socket.socket(socket.AF_INET, socket.SOCK_STREAM)`, `sock.settimeout(2.0)`, `sock.connect((_ip, 443))`.
  - Exceptions classified inside the Worker at [scripts/run_d5_4_live_smoke.py#L438-L456](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py#L438-L456).
  - Control-Plane parser `classify_direct_tcp_probe()` ([scripts/run_d5_4_live_smoke.py#L533-L657](file:///d:/Work/Vibe%20Code/CS2%20Agent/scripts/run_d5_4_live_smoke.py#L533-L657)) formats bounded markers via `_format_bounded_tcp_detail()` (`#L491-L530`), enforces fixed port `443`, validates `ms` and `targets`, prioritizes `CONNECTED` -> `BLOCKED`, and applies `_truncate_report_utf8_bytes()` (`#L136-L169`, `<= 65,536` UTF-8 bytes).
- **Guest Policy & DNS RCODE Probes:**
  - Guest policy read-back: `build_guest_policy_probe_script()` / `classify_guest_policy_probe()` ([repomind/sandbox/diagnostics.py#L37-L165](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/diagnostics.py#L37-L165)).
  - Raw UDP DNS RCODE probe: `build_dns_rcode_probe_script()` / `parse_dns_response_packet()` / `classify_dns_rcode_probe()` ([repomind/sandbox/diagnostics.py#L260-L467](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/diagnostics.py#L260-L467)).
  - Non-zero SDK command return: `SpritesPyAdapter.run_command()` catches `ExecError` and preserves `exit_code`, `stdout`, and `stderr` ([repomind/sandbox/client.py#L153-L193](file:///d:/Work/Vibe%20Code/CS2%20Agent/repomind/sandbox/client.py#L153-L193)).

---

## 4. `ECONNREFUSED` Root Cause Hypotheses (Re-Evaluated)

| # | Hypothesis | Why Possible | Supporting Evidence | Contradicting / Weakening Evidence | Additional Signal to Test | Confidence |
|---|---|---|---|---|---|---|
| **1** | **Destination hosts (`1.1.1.1`, `8.8.8.8`, `9.9.9.9`) actively refuse TCP/443** | Remote hosts can return TCP `RST`. | Literal `errno 111` (`ConnectionRefusedError`). | Physically implausible at **`0.03 ms`–`0.17 ms`** across three independent public anycast HTTPS endpoints (see §4.1). | Compare against unroutable `192.0.2.1:80`; remote `1.1.1.1:443` RTT cannot be `0.03 ms`. | **Extremely Low** |
| **2** | **Sprites platform network filter / egress layer blocks raw IPs (returning `ECONNREFUSED` locally/at host boundary)** | Fly.io 2026 docs explicitly guarantee raw IP connections are blocked unless resolved from an allowed domain and `DNS REFUSED` fails fast; local proxy/egress rejection explains immediate `errno 111`. | Confirmed `DNS_REFUSED` (`rcode=5` from `10.0.0.2:53`), confirmed API policy `deny *`, Fly.io docs stating raw IPs are blocked, and `0.03–0.17 ms` boundary latencies across all 3 endpoints. | Fly.io documentation does not state the exact Linux errno (`111` vs `101`/`113`); `/.sprite/policy/network.json` read as missing via `os.path.exists()`. | Unclipped `DIRECT_TCP_META:SUMMARY` + D5.5.7 `os.stat()` errno + unroutable `192.0.2.1:80` / non-443 check + vendor confirmation of proxy errno. | **High** *(consistent with expected network block; exact mechanism not yet proven)* |
| **3** | **Policy enforcement generates TCP `RST` instead of ICMP `ENETUNREACH` / `EHOSTUNREACH`** | A transparent proxy or `REJECT --reject-with tcp-reset` intentionally generates fast `ECONNREFUSED` (`111`) instead of `ENETUNREACH`/`EHOSTUNREACH` or drop timeout. | Fast fail (`0.03–0.17 ms`) matches Fly.io's fast-fail design documented alongside `DNS REFUSED`. | Exact mechanism (`TCP RST` vs proxy reject vs socket redirect) is undocumented by Fly.io and unobservable via `connect()` alone. | Packet-level/vendor confirmation or host socket inspection. | **High (as hypothesis)** *(TCP RST mechanism is NOT established as fact)* |
| **4** | **Network firewall or upstream gateway (`10.0.0.x`) rejects TCP/443** | Host gateway outside the guest rejects traffic with `ECONNREFUSED`. | `0.03–0.17 ms` latency and `10.0.0.2:53` actively answering `REFUSED`. | Indistinguishable from in-host Sprite egress proxy using `connect()` alone. | `DIRECT_TCP_META:SUMMARY` (`route`, `resolv`) and multi-port / multi-IP probe. | **Medium–High** |
| **5** | **Other guest-local / runtime causes** *(non-policy `iptables` or unready NAT/proxy port independent of `deny *`)* | Local redirect to an unbound socket produces identical `0.03 ms` `ECONNREFUSED`. | Same `0.03–0.17 ms` local error signature; `/.sprite/policy/network.json` returned `missing`. | Weakened by `10.0.0.2:53` actively enforcing documented policy `DNS REFUSED` (`rcode=5`), though not ruled out for L3 without non-443/UDP/IPv6 checks. | `/proc/net/tcp`, `ip route`, `os.stat()` errno (`ENOENT` vs `EACCES`), and non-443/UDP/IPv6 checks. | **Low** |

### 4.1 Why Sub-Millisecond Refusals Across Three Public IPs Make Remote Server Responses Extremely Unlikely
In Run `72d35956e2ce`, `connect()` failed with `ECONNREFUSED (111)` in **`0.17 ms`** (`1.1.1.1:443`), **`0.04 ms`** (`8.8.8.8:443`), and **`0.03 ms`** (`9.9.9.9:443`):
1. **Physical Speed-of-Light / Serialization Floor:** Round-trip times (`0.03 ms`–`0.04 ms`, i.e. 30–40 microseconds) correspond to host-local IPC/hypervisor/virtual-NIC boundary turnaround inside a single physical host—not external WAN transit across Fly's edge, internet peering, and back.
2. **Independent Public Endpoints Accepting Port 443:** `1.1.1.1` (Cloudflare), `8.8.8.8` (Google), and `9.9.9.9` (Quad9) operate independent global anycast HTTPS/DoH services on TCP port `443`. That all three would simultaneously refuse port `443` within 30–170 microseconds is operationally and physically implausible.

---

## 5. What Current Checks Prove

| Проверка | Что доказывает | Чего не доказывает |
|---|---|---|
| **Policy API readback** (`GET /policy/network`) | Control Plane хранит ожидаемое правило `{"domain":"*","action":"deny"}` (документированно неизменяемое изнутри Sprite). | Не доказывает конкретный механизм фильтрации пакетов на уровне ядра/прокси и не заменяет проверку IPv6/UDP/не-443. |
| **Guest policy file readback** (`/.sprite/policy/network.json`) | Проверяет читаемость файла конфигурации внутри гостя; после D5.5.7 даёт точный `os.stat()` errno (`ENOENT` vs `EACCES`). | Не доказывает реальную фильтрацию пакетов. |
| **DNS probe** (`urllib` + raw UDP RCODE) | В Run `72d35956e2ce` экспериментально подтвердил `RCODE=5 (DNS_REFUSED)` от `10.0.0.2:53` в полном соответствии с документацией Fly.io 2026 года. | Само по себе не доказывает блокировку прямых IP/TCP/UDP/IPv6 соединений. |
| **Direct TCP probe** (`connect()` к 3 IPv4/443) | Доказал отсутствие успешного TCP handshake (`CONNECTED`) и зафиксировал отказ за `0.03–0.17 ms` (`ECONNREFUSED 111`). | Не проверяет другие порты/IPv6/UDP и без документации/маршрутной телеметрии не доказывает источник отказа. |
| **`ECONNREFUSED` (`111`)** | Фиксирует немедленный отказ TCP-соединения; **совместим** с ожидаемой блокировкой raw-IP в Sprites. | **Не гарантирован документацией Fly.io как специфичный errno** и не доказывает конкретный механизм (TCP `RST` vs proxy vs routing) без подтверждения провайдера. |
| **`ENETUNREACH` / `EHOSTUNREACH` (`101` / `113`)** | Указывает на отсутствие маршрута или ICMP Unreachable на уровне L3 ядра. | Ограничено проверенными целями (`3 IPv4 :443`); не покрывает IPv6, UDP и другие порты. |

### Scope Limitations Preserved
1. **Only 3 IPv4 addresses tested:** `1.1.1.1`, `8.8.8.8`, `9.9.9.9`.
2. **Only TCP port `443` tested:** Other TCP ports (`80`, `22`, arbitrary high ports) remain untested.
3. **IPv6 not tested:** `AF_INET6` / 6PN egress paths were not probed.
4. **UDP not tested beyond DNS port `53`:** Arbitrary UDP egress (e.g. UDP/443 QUIC) remains untested.

---

## 6. What Remains Unverified

1. Exact Linux kernel/proxy mechanism in Sprites generating `ECONNREFUSED (111)` (whether host proxy closes/rejects with TCP `RST` or another local virtual-network filter acts).
2. Exact `os.stat()` errno for `/.sprite/policy/network.json` (`ENOENT` vs `EACCES` — ready to capture in a future authorized D5.5.7 run).
3. Full `DIRECT_TCP_META:SUMMARY` (`resolv=`, `default_dev=`) masked by the pre-D5.5.7 300-char limit in Run `72d35956e2ce`.
4. Egress behavior across untested ports, IPv6, arbitrary UDP, and link-local/metadata ranges (`169.254.169.254`).

---

## 7. Recommended Diagnostic Plan

All steps preserve `{"domain": "*", "action": "deny"}` and keep existing strict verdict rules unchanged:

| Step | Назначение | Ожидаемые результаты | Возможные ложные интерпретации | Стоимость и риски | Нужен ли новый live Worker | Можно без сети Worker |
|---|---|---|---|---|---|---|
| **1. Observe D5.5.7 telemetry (`os.stat` errno + unclipped `DIRECT_TCP_META:SUMMARY`)** *(already implemented locally)* | Получить точный `stat:ENOENT`/`EACCES` и `resolv=`/`default_dev=` без обрезки 300 символами. | Точный errno файла политики и маршрутный summary. | Наличие или отсутствие файла не доказывает/не опровергает L3-фильтрацию без учёта хостового перехвата. | Минимальный (один будущий одобренный smoke test). | Да (при отдельном разрешении) | Да |
| **2. Fly.io vendor confirmation of raw-IP errno semantics** | Запросить/подтвердить у Fly.io, что raw-IP блокировка в Sprites возвращает `ECONNREFUSED (111)` (или задокументировать конкретный errno). | Официальное подтверждение ожидаемого socket errno для raw-IP block. | Может зависеть от версии платформы/образа Sprite. | Нулевой риск и стоимость. | **Нет** | **Да** |
| **3. Read-only route / IPv6 / non-443 & blackhole diagnostic** *(proposal only)* | Проверить `/proc/net/route`, IPv6 `::`/default route, TCP `:80` к `192.0.2.1` и UDP `connect()` route check. | Мгновенный отказ на `192.0.2.1:80` подтвердит локальную/хостовую блокировку независимо от публичных серверов. | Всё равно не проверяет все 65535 портов и протоколы. | Очень низкий риск; требует отдельного одобрения кода/запуска. | Да (в будущем этапе) | Да |

---

## 8. Security Risks

1. **Do Not Relax `ECONNREFUSED` Rule Unilaterally:** Even though `ECONNREFUSED (111)` aligns strongly with Sprites' documented raw-IP block + `0.03–0.17 ms` latency, Fly.io docs do not guarantee `errno 111`; relaxing the classifier without platform confirmation or multi-port checks would weaken future drift detection.
2. **Untested Egress Vectors:** Only IPv4 TCP/443 (`3` IPs) and UDP/53 DNS (`10.0.0.2`) have been probed directly; IPv6, arbitrary UDP, and non-443 TCP remain unverified empirically.

---

## 9. Go / No-Go Recommendation

- **Status for Direct Automated `PASS` via Current Classifier:** Still **`PASS WITH CONDITIONS` / `NO-GO` for silent rule relaxation** (`ECONNREFUSED` stays `INCONCLUSIVE`, verdict logic untouched).
- **Updated Readiness Assessment (D5.5.9 Reconciliation):**
  - Fly.io's 2026 documentation + Run `72d35956e2ce` DNS `RCODE=5 (REFUSED)` + sub-millisecond `0.03–0.17 ms` refusals across three independent public HTTPS servers provide **strong combined evidence** that Sprites' external deny-all network policy is active and blocking both DNS and raw-IP TCP/443 connections.
  - **Remaining condition before moving to Stage D6+ (untrusted execution):** Either obtain explicit operator architectural sign-off accepting Fly.io's documented external network policy guarantees alongside D5.5.7 telemetry (`os.stat` + unclipped `META`), **or** execute one separately authorized non-weakening diagnostic verification covering `192.0.2.1:80` / IPv6 / UDP route checks first.

