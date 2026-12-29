# Meeting Intelligence Agent — Concurrent Load Testing Report

**Execution Timestamp:** `2026-12-29T14:40:02.456970+00:00`  
**Evaluation Scope:** 10, 25, and 50 simultaneous audio upload requests to FastAPI backend.

---

## 1. Concurrency Benchmark Summary

| Concurrency | Success Rate | Requests/sec | Throughput (MB/s) | p50 Latency (s) | p95 Latency (s) | p99 Latency (s) | RSS Delta (MB) |
|:-----------:|:------------:|:------------:|:-----------------:|:---------------:|:---------------:|:---------------:|:--------------:|
| **10** | 100.0% | 114.29 | 228.58 MB/s | 0.0807s | 0.0868s | 0.0868s | +0.0 MB |
| **25** | 100.0% | 145.79 | 291.58 MB/s | 0.1637s | 0.1704s | 0.1707s | +0.0 MB |
| **50** | 100.0% | 161.59 | 323.18 MB/s | 0.3031s | 0.3062s | 0.3074s | +0.0 MB |

## 2. Saturation & Breaking Point Analysis

| Concurrency | p50 Latency | p95 Latency | Relative Degradation | Saturation State | Diagnostic Notes |
|:-----------:|:-----------:|:-----------:|:--------------------:|:----------------:|:-----------------|
| **10** | 0.0807s | 0.0868s | 1.0x baseline | ✅ **NORMAL** | Optimal throughput |
| **25** | 0.1637s | 0.1704s | 1.96x baseline | ✅ **NORMAL** | Optimal throughput |
| **50** | 0.3031s | 0.3062s | 3.53x baseline | ⚠️ **SATURATED (>3x)** | Latency spike > 3x over baseline |

## 3. Failure Taxonomy Breakdown

| Concurrency | Timeouts | OOM / Resource | Rate Limits (429) | Validation Errors | Server Errors | Connection Drops |
|:-----------:|:--------:|:--------------:|:-----------------:|:-----------------:|:-------------:|:----------------:|
| **10** | 0 | 0 | 0 | 0 | 0 | 0 |
| **25** | 0 | 0 | 0 | 0 | 0 | 0 |
| **50** | 0 | 0 | 0 | 0 | 0 | 0 |

## 4. Production Sizing & Architecture Recommendations

- **Recommended Max Concurrency per Node:** `25` concurrent uploads.
- **Identified Breaking Point:** `50` concurrent workers without horizontal replica scaling.
- **Worker Pool Architecture:** Sized for `4` worker replicas with `8GB` RAM each.
- **Redis Queue Buffer:** `512MB` maxmemory with `volatile-lru` eviction policy.
- **Audio File Safeguard:** `50MB` hard upload limit enforced by reverse proxy.
- **Rate Limiting Policy:** Enforce per-user token bucket at 10 uploads/min to prevent queue saturation.
