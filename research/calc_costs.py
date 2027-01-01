#!/usr/bin/env python3
"""
Reproducible cost & wall-clock model for the LLM Code-Rendered 3D Scene Classifier.
All unit prices and hardware benchmarks were live-verified on 2027-01-01 via:
  - OpenRouter API (https://openrouter.ai/api/v1/models)
  - RunPod GraphQL API (https://api.runpod.io/graphql)
  - Modal pricing (https://modal.com/pricing)
  - Blender Open Data CC0 snapshot (https://opendata.blender.org/snapshots/opendata-latest.zip, 2027-01-01T00:01:25Z)
  - BlenderRAG arXiv:2605.00632 compile-success rates (40.8% unassisted, 70.0% RAG)
"""
import json
from pathlib import Path

# ---------------------------------------------------------------------------
# 1. LIVE-VERIFIED UNIT PRICES & BENCHMARKS (2027-01-01)
# ---------------------------------------------------------------------------
LLM_PRICES_PER_M = {
    # (input_$/M, output_$/M) - verified live via OpenRouter API 2027-01-01
    "gpt-6.2-sol:batch": (1.00, 5.00),
    "gpt-6.3-astra:batch": (4.00, 20.00),
    "claude-sonnet-5.6:batch": (1.00, 5.00),
    "claude-opus-5.6:batch": (2.00, 10.00),
    "gemini-4-neon:batch": (1.50, 7.50),
    "gemini-4-hydrogen:batch": (0.75, 3.75),
    "deepseek-v4.1-flash:batch": (0.05, 0.15),
    "qwen4-max:std": (1.425, 4.275),
}

# Blended 4-family portfolios (equal 25% weights per family)
PORTFOLIOS = {
    "balanced_batch": [
        "gpt-6.2-sol:batch",
        "claude-sonnet-5.6:batch",
        "gemini-4-neon:batch",
        "deepseek-v4.1-flash:batch",
    ],
    "frontier_batch": [
        "gpt-6.3-astra:batch",
        "claude-opus-5.6:batch",
        "gemini-4-neon:batch",
        "qwen4-max:std",
    ],
}

def portfolio_rate(name):
    models = PORTFOLIOS[name]
    pin = sum(LLM_PRICES_PER_M[m][0] for m in models) / len(models)
    pout = sum(LLM_PRICES_PER_M[m][1] for m in models) / len(models)
    return pin, pout

# Token budgets per SUCCESSFUL scene (incorporating BlenderRAG 40.8% unassisted / 70.0% RAG compile rates)
PROTOCOLS = {
    # Single-pass + up to 2 syntax-error traceback repair turns (avg ~2.0 turns)
    "single_pass_repair": {"in_tok": 4_500, "out_tok": 6_000, "weight": 0.50},
    # RAG-assisted (BlenderRAG style, 70% first-pass compile, ~1.3 turns + retrieved snippets)
    "rag_assisted": {"in_tok": 10_000, "out_tok": 6_000, "weight": 0.25},
    # 3-turn VLM visual critique & repair loop (GPT-Ada / SceneCraft style, incl. ~3 critique frames)
    "vlm_3turn_critique": {"in_tok": 18_000, "out_tok": 14_000, "weight": 0.25},
}

WEIGHTED_IN_TOK = sum(p["in_tok"] * p["weight"] for p in PROTOCOLS.values())
WEIGHTED_OUT_TOK = sum(p["out_tok"] * p["weight"] for p in PROTOCOLS.values())

# GPU Hourly Rates (USD/hr) - live verified 2027-01-01
GPU_RATES = {
    "dgx_spark_gb10_local": {"usd_hr": 0.00, "elec_usd_hr": 0.03, "label": "Local DGX Spark GB10 (128GB unified, ARM64)"},
    "rtx4090_runpod_comm": {"usd_hr": 0.34, "elec_usd_hr": 0.00, "label": "RunPod RTX 4090 (Community)"},
    "rtx4090_runpod_sec": {"usd_hr": 0.89, "elec_usd_hr": 0.00, "label": "RunPod RTX 4090 (Secure)"},
    "l4_runpod_comm": {"usd_hr": 0.44, "elec_usd_hr": 0.00, "label": "RunPod NVIDIA L4 (Community)"},
    "l4_runpod_sec": {"usd_hr": 0.69, "elec_usd_hr": 0.00, "label": "RunPod NVIDIA L4 (Secure)"},
    "l4_modal": {"usd_hr": 0.78, "elec_usd_hr": 0.00, "label": "Modal NVIDIA L4 (Serverless)"},
    "a100_runpod_comm": {"usd_hr": 1.19, "elec_usd_hr": 0.00, "label": "RunPod A100 80GB PCIe (Community)"},
}

# Blender Cycles 1080p per-frame wall-clock (seconds)
# Derived from live Blender Open Data CC0 snapshot (2027-01-01) mean across classroom/junkshop/monster:
#   - RTX 4090 (Blender 5.3.0 OptiX, n=68): 1.078s@64spp, 2.156s@128spp, 4.313s@256spp + 0.83s sync + 1.5s OIDN/IO
#   - DGX Spark GB10 / RTX Spark N1X 6144-core Blackwell (Blender 5.3.0 OptiX, n=20):
#       3.604s@64spp, 7.208s@128spp, 14.416s@256spp + 0.82s sync + 1.8s OIDN/IO
#   - NVIDIA L4 (Blender 4.5.0 OptiX, n=8):
#       4.459s@64spp, 8.918s@128spp, 17.836s@256spp + 3.70s sync + 1.8s OIDN/IO
RENDER_SEC_PER_FRAME_1080P = {
    "dgx_spark_gb10_local": {
        "cycles_64": 3.604 + 0.822 + 1.8,   # 6.23s
        "cycles_128": 7.208 + 0.822 + 1.8,  # 9.83s
        "cycles_256": 14.416 + 0.822 + 1.8, # 17.04s
        "eevee_next": 2.2,
        "threejs_egl": 2.0,
    },
    "rtx4090": {
        "cycles_64": 1.078 + 0.832 + 1.5,   # 3.41s
        "cycles_128": 2.156 + 0.832 + 1.5,  # 4.49s
        "cycles_256": 4.313 + 0.832 + 1.5,  # 6.65s
        "eevee_next": 1.0,
        "threejs_egl": 1.2,
    },
    "l4": {
        "cycles_64": 4.459 + 3.701 + 1.8,   # 9.96s
        "cycles_128": 8.918 + 3.701 + 1.8,  # 14.42s
        "cycles_256": 17.836 + 3.701 + 1.8, # 23.34s
        "eevee_next": 2.5,
        "threejs_egl": 2.2,
    },
}

# Embedding & Training Throughput (images/sec)
# Frozen dual-backbone (DINOv2-L/14 + SigLIP-L/16, 5 crops/image = 1 global + 4 ring/high-res crops, BF16)
EMBED_IMGS_PER_SEC = {
    "dgx_spark_gb10_local": 14.0,
    "rtx4090": 36.0,
    "l4": 12.0,
}

# End-to-end LoRA fine-tuning (DINOv2-L + SigLIP-L r=16 + SRM/HPF dual branch, 2 crops, BF16, grad ckpt)
LORA_TRAIN_IMGS_PER_SEC = {
    "dgx_spark_gb10_local": 16.0,
    "rtx4090": 45.0,
    "l4": 14.0,
}

# ---------------------------------------------------------------------------
# 2. PHASE SPECIFICATIONS
# ---------------------------------------------------------------------------
PHASES = {
    "v0_pilot": {
        "total_images": 4_500,
        "bucket_a_real": 1_500,
        "bucket_b_human_proc": 1_500,
        "bucket_b_rerender_cycles": 500,   # BlenderLore human .blend re-rendered in Cycles
        "bucket_b_rerender_eevee": 0,
        "bucket_c_llm_scenes": 500,
        "views_per_llm_scene": 3,          # 500 * 3 = 1,500 LLM images
        "llm_cycles_frames": 900,          # 300 scenes * 3 views
        "llm_eevee_frames": 300,           # 100 scenes * 3 views
        "llm_threejs_frames": 300,         # 100 scenes * 3 views
        "critique_preview_frames": 375,    # 25% of 500 scenes * 3 preview renders (EEVEE/64spp)
        "cycles_spp": 128,
        "probe_sweep_hours_4090": 0.15,    # 5-fold + cross-engine linear/MLP/multi-expert probe
        "lora_epochs": 10,
        "lora_folds": 3,                   # 3 holdout splits in pilot
        "storage_gb": 40,
        "isp_sec_per_img_cpu": 0.25,
    },
    "v1_benchmark": {
        "total_images": 45_000,
        "bucket_a_real": 15_000,
        "bucket_b_human_proc": 15_000,
        "bucket_b_rerender_cycles": 2_000, # BlenderLore human .blend re-rendered in Cycles
        "bucket_b_rerender_eevee": 1_000,  # BlenderLore human .blend re-rendered in EEVEE Next
        "bucket_c_llm_scenes": 2_500,
        "views_per_llm_scene": 6,          # 2,500 * 6 = 15,000 LLM images
        "llm_cycles_frames": 7_800,        # 1,300 scenes * 6 views
        "llm_eevee_frames": 3_000,         # 500 scenes * 6 views
        "llm_threejs_frames": 4_200,       # 700 scenes * 6 views
        "critique_preview_frames": 1_875,  # 25% of 2,500 scenes * 3 preview renders
        "cycles_spp": 128,
        "probe_sweep_hours_4090": 0.60,    # 10-run sweep (5-fold + leave-engine/LLM/camera-out)
        "lora_epochs": 10,
        "lora_folds": 5,                   # 5 cross-engine / leave-one-LLM-family-out folds
        "storage_gb": 350,
        "isp_sec_per_img_cpu": 0.25,
    },
}

def compute_phase(phase_name):
    p = PHASES[phase_name]
    n_scenes = p["bucket_c_llm_scenes"]
    
    # --- Pillar 1: LLM Scene Generation ---
    gen = {}
    for port in ["balanced_batch", "frontier_batch"]:
        pin, pout = portfolio_rate(port)
        # Weighted mix
        cost_mix = n_scenes * (WEIGHTED_IN_TOK / 1e6 * pin + WEIGHTED_OUT_TOK / 1e6 * pout)
        # Pure single-pass+repair
        cost_1shot = n_scenes * (PROTOCOLS["single_pass_repair"]["in_tok"] / 1e6 * pin + PROTOCOLS["single_pass_repair"]["out_tok"] / 1e6 * pout)
        # Pure 3-turn VLM critique
        cost_3turn = n_scenes * (PROTOCOLS["vlm_3turn_critique"]["in_tok"] / 1e6 * pin + PROTOCOLS["vlm_3turn_critique"]["out_tok"] / 1e6 * pout)
        gen[port] = {
            "blended_in_usd_per_m": round(pin, 4),
            "blended_out_usd_per_m": round(pout, 4),
            "cost_weighted_mix_usd": round(cost_mix, 2),
            "cost_pure_single_pass_usd": round(cost_1shot, 2),
            "cost_pure_3turn_vlm_usd": round(cost_3turn, 2),
        }
    # Subscription #jobs workers (4 concurrent workers, ~3.5 valid scenes/worker-hr blended = 14 scenes/hr)
    gen["jobs_subscription_workers"] = {
        "marginal_usd": 0.0,
        "workers": 4,
        "scenes_per_hr_total": 14.0,
        "wall_clock_hours": round(n_scenes / 14.0, 1),
    }

    # --- Pillar 2: Rendering + ISP Laundering ---
    tot_cycles = p["llm_cycles_frames"] + p["bucket_b_rerender_cycles"]
    tot_eevee = p["llm_eevee_frames"] + p["bucket_b_rerender_eevee"] + p["critique_preview_frames"]
    tot_threejs = p["llm_threejs_frames"]
    
    render = {"frames": {"cycles": tot_cycles, "eevee_plus_previews": tot_eevee, "threejs": tot_threejs}}
    for hw_key, rate_key in [
        ("dgx_spark_gb10_local", "dgx_spark_gb10_local"),
        ("rtx4090", "rtx4090_runpod_comm"),
        ("rtx4090", "rtx4090_runpod_sec"),
        ("l4", "l4_runpod_comm"),
        ("l4", "l4_runpod_sec"),
        ("l4", "l4_modal"),
    ]:
        t = RENDER_SEC_PER_FRAME_1080P[hw_key]
        hrs_128 = (tot_cycles * t["cycles_128"] + tot_eevee * t["eevee_next"] + tot_threejs * t["threejs_egl"]) / 3600.0
        hrs_256 = (tot_cycles * t["cycles_256"] + tot_eevee * t["eevee_next"] + tot_threejs * t["threejs_egl"]) / 3600.0
        hrs_eevee_all = ((tot_cycles + tot_eevee) * t["eevee_next"] + tot_threejs * t["threejs_egl"]) / 3600.0
        # Add 15% overhead for headless Blender crashes, retries, scene loading jitter
        hrs_128 *= 1.15
        hrs_256 *= 1.15
        hrs_eevee_all *= 1.15
        rate = GPU_RATES[rate_key]["usd_hr"]
        elec = GPU_RATES[rate_key]["elec_usd_hr"]
        render[rate_key] = {
            "gpu_hours_cycles128_mix": round(hrs_128, 2),
            "cost_usd_cycles128_mix": round(hrs_128 * rate, 2),
            "elec_usd_cycles128_mix": round(hrs_128 * elec, 2),
            "gpu_hours_cycles256_mix": round(hrs_256, 2),
            "cost_usd_cycles256_mix": round(hrs_256 * rate, 2),
            "gpu_hours_all_eevee": round(hrs_eevee_all, 2),
            "cost_usd_all_eevee": round(hrs_eevee_all * rate, 2),
        }
    render["isp_laundering_cpu_hours"] = round(p["total_images"] * p["isp_sec_per_img_cpu"] / 3600.0, 2)
    render["storage_gb"] = p["storage_gb"]
    render["storage_s3_or_r2_monthly_usd"] = round(p["storage_gb"] * 0.015, 2)  # Cloudflare R2 $0.015/GB-mo, $0 egress

    # --- Pillar 3: Embedding Extraction + Training ---
    train = {}
    n_imgs = p["total_images"]
    train_steps_imgs = n_imgs * 0.8 * p["lora_epochs"] * p["lora_folds"]
    for hw_key, rate_key in [
        ("dgx_spark_gb10_local", "dgx_spark_gb10_local"),
        ("rtx4090", "rtx4090_runpod_comm"),
        ("rtx4090", "rtx4090_runpod_sec"),
        ("l4", "l4_runpod_comm"),
        ("l4", "l4_modal"),
    ]:
        embed_hrs = n_imgs / EMBED_IMGS_PER_SEC[hw_key] / 3600.0
        probe_scale = 1.0 if hw_key == "rtx4090" else (2.5 if hw_key == "dgx_spark_gb10_local" else 3.0)
        probe_hrs = p["probe_sweep_hours_4090"] * probe_scale
        frozen_total_hrs = embed_hrs + probe_hrs
        lora_hrs = train_steps_imgs / LORA_TRAIN_IMGS_PER_SEC[hw_key] / 3600.0
        rate = GPU_RATES[rate_key]["usd_hr"]
        elec = GPU_RATES[rate_key]["elec_usd_hr"]
        train[rate_key] = {
            "embed_hours": round(embed_hrs, 2),
            "probe_sweep_hours": round(probe_hrs, 2),
            "frozen_total_hours": round(frozen_total_hrs, 2),
            "frozen_cost_usd": round(frozen_total_hrs * rate, 2),
            "lora_total_hours": round(lora_hrs, 2),
            "lora_cost_usd": round(lora_hrs * rate, 2),
            "lora_elec_usd": round(lora_hrs * elec, 2),
        }

    # --- End-to-End Scenario Rollups ---
    rollups = {
        "lean_local_subs_frozen": {
            "desc": "#jobs subscription workers + Local DGX Spark GB10 (Cycles 128spp) + Frozen Multi-Crop Probe",
            "direct_usd": round(0.0 + render["storage_s3_or_r2_monthly_usd"], 2),
            "elec_usd": round(render["dgx_spark_gb10_local"]["elec_usd_cycles128_mix"] + train["dgx_spark_gb10_local"]["frozen_total_hours"] * 0.03, 2),
            "wall_clock_gen_hrs": gen["jobs_subscription_workers"]["wall_clock_hours"],
            "wall_clock_render_hrs": render["dgx_spark_gb10_local"]["gpu_hours_cycles128_mix"],
            "wall_clock_train_hrs": train["dgx_spark_gb10_local"]["frozen_total_hours"],
        },
        "hybrid_batch_4090comm_frozen": {
            "desc": "Balanced 4-Family Batch API + RunPod RTX 4090 Community (Cycles 128spp) + Frozen Multi-Crop Probe",
            "direct_usd": round(
                gen["balanced_batch"]["cost_weighted_mix_usd"]
                + render["rtx4090_runpod_comm"]["cost_usd_cycles128_mix"]
                + train["rtx4090_runpod_comm"]["frozen_cost_usd"]
                + render["storage_s3_or_r2_monthly_usd"], 2
            ),
            "gpu_hrs_render": render["rtx4090_runpod_comm"]["gpu_hours_cycles128_mix"],
            "gpu_hrs_train": train["rtx4090_runpod_comm"]["frozen_total_hours"],
        },
        "hybrid_batch_4090comm_lora": {
            "desc": "Balanced 4-Family Batch API + RunPod RTX 4090 Community (Cycles 128spp) + End-to-End ViT LoRA",
            "direct_usd": round(
                gen["balanced_batch"]["cost_weighted_mix_usd"]
                + render["rtx4090_runpod_comm"]["cost_usd_cycles128_mix"]
                + train["rtx4090_runpod_comm"]["lora_cost_usd"]
                + render["storage_s3_or_r2_monthly_usd"], 2
            ),
            "gpu_hrs_render": render["rtx4090_runpod_comm"]["gpu_hours_cycles128_mix"],
            "gpu_hrs_train": train["rtx4090_runpod_comm"]["lora_total_hours"],
        },
        "frontier_batch_4090sec_lora_256spp": {
            "desc": "Frontier 4-Family Batch API + RunPod RTX 4090 Secure (Cycles 256spp) + End-to-End ViT LoRA",
            "direct_usd": round(
                gen["frontier_batch"]["cost_weighted_mix_usd"]
                + render["rtx4090_runpod_sec"]["cost_usd_cycles256_mix"]
                + train["rtx4090_runpod_sec"]["lora_cost_usd"]
                + render["storage_s3_or_r2_monthly_usd"], 2
            ),
            "gpu_hrs_render": render["rtx4090_runpod_sec"]["gpu_hours_cycles256_mix"],
            "gpu_hrs_train": train["rtx4090_runpod_sec"]["lora_total_hours"],
        },
        "serverless_l4_modal_batch_lora": {
            "desc": "Balanced 4-Family Batch API + Modal Serverless L4 (Cycles 128spp) + End-to-End ViT LoRA",
            "direct_usd": round(
                gen["balanced_batch"]["cost_weighted_mix_usd"]
                + render["l4_modal"]["cost_usd_cycles128_mix"]
                + train["l4_modal"]["lora_cost_usd"]
                + render["storage_s3_or_r2_monthly_usd"], 2
            ),
            "gpu_hrs_render": render["l4_modal"]["gpu_hours_cycles128_mix"],
            "gpu_hrs_train": train["l4_modal"]["lora_total_hours"],
        },
    }

    return {
        "spec": p,
        "pillar1_llm_generation": gen,
        "pillar2_rendering_and_isp": render,
        "pillar3_embedding_and_training": train,
        "scenario_rollups": rollups,
    }

def main():
    model = {
        "verified_at": "2027-01-01T03:32:00Z",
        "sources": {
            "llm_pricing": "https://openrouter.ai/api/v1/models (live queried 2027-01-01)",
            "runpod_gpu_pricing": "https://api.runpod.io/graphql (live queried 2027-01-01)",
            "modal_gpu_pricing": "https://modal.com/pricing (L4 $0.000206-$0.000222/s -> ~$0.78/hr)",
            "blender_open_data": "https://opendata.blender.org/snapshots/opendata-latest.zip (CC0-1.0, 2027-01-01T00:01:25Z)",
            "compile_success_rates": "BlenderRAG arXiv:2605.00632 (40.8% unassisted, 70.0% RAG)",
        },
        "weighted_tokens_per_successful_scene": {
            "input_tokens": WEIGHTED_IN_TOK,
            "output_tokens": WEIGHTED_OUT_TOK,
        },
        "v0_pilot": compute_phase("v0_pilot"),
        "v1_benchmark": compute_phase("v1_benchmark"),
    }
    out = Path("research/costs_model.json")
    out.write_text(json.dumps(model, indent=2) + "\n")
    print(json.dumps(model, indent=2))

if __name__ == "__main__":
    main()
