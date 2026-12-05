#!/usr/bin/env bash
# Download every model file Sean's 21 workflows need into the host ComfyUI
# install (~/.mtplx/comfyui/ComfyUI/models). ~230 GB total; run it detached:
#
#   nohup ./fetch_models.sh > ~/.mtplx/logs/comfy-fetch.log 2>&1 &
#
# Idempotent: `hf download` skips files that are already complete, every file
# gets up to 6 attempts, and each family prints a "-DONE-" marker line when
# all of its files are present (completion = marker/size check, never hope).
# Gated repos (FLUX.3 Klein, LTX 2.5) need the license accepted once with the
# host's HF account (hf auth login), like TRELLIS and H3-Video before them.
#
#   ./fetch_models.sh --check            # list what is missing, download nothing
#   ./fetch_models.sh ming fibo          # only these families (or: all)
#
# The xet CDN is slow from this host (~1-3 MB/s, sometimes worse): if a family
# crawls, kill it and re-run — it resumes. The curl-fetch scripts in ~/.mtplx
# (q4ou-curl-fetch.sh template) are the fallback for single huge files.
set -u

COMFY_ROOT="${COMFY_ROOT:-$HOME/.mtplx/comfyui}"
MODELS="$COMFY_ROOT/ComfyUI/models"
HF="$COMFY_ROOT/.venv/bin/hf"
[ -x "$HF" ] || HF="$(command -v hf || true)"
LOG="${COMFY_FETCH_LOG:-$HOME/.mtplx/logs/comfy-fetch.log}"
mkdir -p "$(dirname "$LOG")"

# family|repo|path-in-repo|dest under models/ — dest defaults to the repo path
# when it already starts with the right subfolder (G's mirrors need the move).
FILES=(
# H. Ming Image 0.2 (bf16 — the family most likely to run on MPS as-is)
"ming|Comfy-Org/Ming-Image|diffusion_models/ming_image_0.2_design_bf16.safetensors|"
"ming|Comfy-Org/Ming-Image|text_encoders/ming_image_0.2_ling_mini_2.0_w4a8.safetensors|"
"ming|Comfy-Org/Ming-Image|vae/ming_image_vae_bf16.safetensors|"
# J. Ideogram v4 (fp8_scaled)
"ideogram|Comfy-Org/Ideogram-4|diffusion_models/ideogram4_fp8_scaled.safetensors|"
"ideogram|Comfy-Org/Ideogram-4|diffusion_models/ideogram4_unconditional_fp8_scaled.safetensors|"
"ideogram|Comfy-Org/Ideogram-4|text_encoders/qwen3vl_8b_fp8_scaled.safetensors|"
# I. Fibo 2.0 (shares qwen3vl_4b_int8 + flux2-vae with B)
"fibo|Comfy-Org/Fibo-2.0|diffusion_models/fibo2_dev_int8_convrot.safetensors|"
"fibo|Comfy-Org/Fibo-2.0|text_encoders/qwen3vl_4b_int8_convrot.safetensors|"
"fibo|Comfy-Org/Fibo-2.0|vae/flux2-vae.safetensors|"
# A. Qwen-Image 2.1 (int8_convrot)
"qwen_image_2_1|Comfy-Org/Qwen-Image-2.1|diffusion_models/qwen_image_2.1_int8_convrot.safetensors|"
"qwen_image_2_1|Comfy-Org/Qwen-Image-2.1|diffusion_models/qwen_image_2.1_turbo_int8_convrot.safetensors|"
"qwen_image_2_1|Comfy-Org/Qwen-Image-2.1|text_encoders/qwen3vl_8b_int8_convrot.safetensors|"
"qwen_image_2_1|Comfy-Org/Qwen-Image-2.1|text_encoders/qwen3.5_9b_qwen_image_2.1_pe_t2i.int8_convrot.safetensors|"
"qwen_image_2_1|Comfy-Org/Qwen-Image-2.1|text_encoders/qwen3.5_9b_qwen_image_2.1_pe_i2i.int8_convrot.safetensors|"
"qwen_image_2_1|Comfy-Org/Qwen-Image-2.1|vae/qwen_image_2.1_vae_bf16.safetensors|"
# D. MiniMax-H3 Image (nvfp4_awq text encoder is shared with E)
"minimax_h3_image|Comfy-Org/MiniMax-H3-Image|diffusion_models/minimax_h3_image_pruned_int8_convrot.safetensors|"
"minimax_h3_image|Comfy-Org/MiniMax-H3-Image|text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors|"
"minimax_h3_image|Comfy-Org/MiniMax-H3-Image|text_encoders/qwen3.5_9b_w4a8_gptq.safetensors|"
"minimax_h3_image|Comfy-Org/MiniMax-H3-Image|vae/minimax_h3_image_vae_fp16.safetensors|"
# E. MiniMax-H3 Video
"minimax_h3_video|Comfy-Org/MiniMax-H3|diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors|"
"minimax_h3_video|Comfy-Org/MiniMax-H3|loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors|"
"minimax_h3_video|Comfy-Org/MiniMax-H3|vae/minimax_h3_video_vae_int8_convrot.safetensors|"
"minimax_h3_video|Comfy-Org/MiniMax-H3|vae/minimax_h3_audio_vae_fp32.safetensors|"
# C. Krea 2 Turbo (fp8_scaled)
"krea_2|Comfy-Org/Krea-2|diffusion_models/krea2_turbo_fp8_scaled.safetensors|"
"krea_2|Comfy-Org/Krea-2|text_encoders/qwen3vl_4b_fp8_scaled.safetensors|"
"krea_2|Comfy-Org/Krea-2|vae/qwen_image_vae.safetensors|"
"krea_2|Comfy-Org/Krea-2|loras/krea2_style_reference.safetensors|"
# B. FLUX.3 Klein (gated: accept the FLUX license on the repo page)
"flux_3_klein|black-forest-labs/flux-3-image-klein-comfy|diffusion_models/flux3-image-klein-int8-convrot.safetensors|"
"flux_3_klein|black-forest-labs/flux-3-image-klein-comfy|text_encoders/qwen3.5_9b_flux3_prompt_upsampler_w4a8.safetensors|"
# F. LTX 2.5 (gated: accept the LTX community license; gemma-4 TE is ungated)
"ltx_2_5|Lightricks/LTX-2.5|diffusion_models/ltx-2.5-22b-distilled-transformer-comfy-int8-convrot.safetensors|"
"ltx_2_5|Lightricks/LTX-2.5|text_encoders/gemma4-12b-with-proj-ltx-2.5-comfy-int8-convrot.safetensors|"
"ltx_2_5|Lightricks/LTX-2.5|latent_upscale_models/ltx-2.5-latent-spatial-upscaler-x2-bf16-1.0.safetensors|"
"ltx_2_5|Lightricks/LTX-2.5|vae/ltx-2.5-video-vae-bf16.safetensors|"
"ltx_2_5|Lightricks/LTX-2.5|vae/ltx-2.5-audio-vae-bf16.safetensors|"
"ltx_2_5|Comfy-Org/gemma-4|text_encoders/gemma4_e2b_it_int8_convrot.safetensors|"
# G. FLUX Fill outpaint (ungated mirrors of the official repos)
"flux_fill|Comfy-Org/flux1-dev|split_files/diffusion_models/flux1-fill-dev.safetensors|diffusion_models/flux1-fill-dev.safetensors"
"flux_fill|Comfy-Org/Lumina_Image_2.0_Repackaged|split_files/vae/ae.safetensors|vae/ae.safetensors"
"flux_fill|comfyanonymous/flux_text_encoders|t5xxl_fp16.safetensors|text_encoders/t5xxl_fp16.safetensors"
"flux_fill|comfyanonymous/flux_text_encoders|clip_l.safetensors|text_encoders/clip_l.safetensors"
)
# G's RealESRGAN export model comes from GitHub, not HF:
PTH_URL="https://github.com/Xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth"

CHECK=0
WANT=""
for a in "$@"; do
  case "$a" in
    --check) CHECK=1 ;;
    all) WANT="" ;;
    *) WANT="$WANT $a" ;;
  esac
done

wanted() { # family -> 0 when in scope (bash 3.2 safe: no empty-array expansion)
  [ -z "$WANT" ] && return 0
  case " $WANT " in *" $1 "*) return 0 ;; *) return 1 ;; esac
}

log() { echo "$(date '+%F %T') $*" | tee -a "$LOG" >&2; }

missing_files() { # prints "family<TAB>dest" for every absent/zero-byte file
  local line fam repo path dest
  for line in "${FILES[@]}"; do
    IFS='|' read -r fam repo path dest <<< "$line"
    wanted "$fam" || continue
    dest="${dest:-$path}"
    [ -s "$MODELS/$dest" ] || printf '%s\t%s\n' "$fam" "$dest"
  done
  if wanted flux_fill && [ ! -s "$MODELS/upscale_models/RealESRGAN_x4plus.pth" ]; then
    printf 'flux_fill\tupscale_models/RealESRGAN_x4plus.pth\n'
  fi
}

if [ "$CHECK" = 1 ]; then
  n=$(missing_files | wc -l | tr -d ' ')
  if [ "$n" = 0 ]; then echo "all model files present"; else
    echo "missing $n file(s):"; missing_files | sort | awk -F'\t' '{print "  " $1 ": " $2}'
  fi
  exit 0
fi

[ -x "$HF" ] || { echo "no hf CLI: install huggingface_hub into $COMFY_ROOT/.venv first"; exit 1; }

done_fams=""
for line in "${FILES[@]}"; do
  IFS='|' read -r fam repo path dest <<< "$line"
  wanted "$fam" || continue
  case " $done_fams " in *" $fam "*) continue ;; esac
  done_fams+=" $fam"
  log "== family $fam"
done

# download pass (grouped by family so a family finishes before the next starts)
for line in "${FILES[@]}"; do
  IFS='|' read -r fam repo path dest <<< "$line"
  wanted "$fam" || continue
  dest="${dest:-$path}"
  target="$MODELS/$dest"
  [ -s "$target" ] && continue
  mkdir -p "$(dirname "$target")"
  ok=0
  for try in 1 2 3 4 5 6; do
    log "-- $fam: $repo/$path (attempt $try)"
    if "$HF" download "$repo" "$path" --local-dir "$MODELS" >>"$LOG" 2>&1; then
      # hf places the file at <MODELS>/<path>; move it when dest differs
      src="$MODELS/$path"
      if [ "$src" != "$target" ]; then
        [ -f "$src" ] && mv "$src" "$target"
        # clean the now-empty split_files tree
        find "$MODELS/split_files" -type d -empty -delete 2>/dev/null
      fi
      [ -s "$target" ] && { ok=1; break; }
    fi
    sleep 15
  done
  [ "$ok" = 1 ] && log "OK $fam: $dest" || log "FAIL $fam: $dest (see log above)"
done

# GitHub-sourced file (RealESRGAN export model), resumable curl
if wanted flux_fill && [ ! -s "$MODELS/upscale_models/RealESRGAN_x4plus.pth" ]; then
  mkdir -p "$MODELS/upscale_models"
  for try in 1 2 3; do
    log "-- flux_fill: RealESRGAN_x4plus.pth (attempt $try)"
    curl -sfL -C - -o "$MODELS/upscale_models/RealESRGAN_x4plus.pth" "$PTH_URL" && break
    sleep 10
  done
fi

# per-family completion markers: a family is DONE when every its file exists
for fam in $done_fams; do
  if missing_files | awk -F'\t' -v f="$fam" '$1==f{found=1} END{exit !found}'; then
    log "INCOMPLETE $fam"
  else
    log "FAMILY-DONE $fam $(date '+%F %T')"
  fi
done
log "FETCH-EXIT"
