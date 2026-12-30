#!/usr/bin/env bash
# Prepares the voice tools in a folder of their own. Can be run again: it only fetches what is missing.
# Usage: studio/setup.sh [folder]   (default: ~/.nicoco-studio, about 10 GB)
set -euo pipefail
HOME_DIR="${1:-${NICOCO_STUDIO:-$HOME/.nicoco-studio}}"
mkdir -p "$HOME_DIR"
cd "$HOME_DIR"
export MAMBA_ROOT_PREFIX="$HOME_DIR/root"

if [ ! -e env.ok ]; then
  if [ ! -x mm/bin/micromamba ]; then
    mkdir -p mm
    curl -sSfL https://conda.anaconda.org/conda-forge/linux-64/micromamba-2.0.5-0.tar.bz2 | tar xj -C mm bin/micromamba
  fi
  # PyTorch from conda-forge: its server is often allowed where download.pytorch.org is not.
  ./mm/bin/micromamba create -y -q -n t -c conda-forge python=3.12 "pytorch=*=cpu_mkl*" torchaudio pip libsndfile sox ffmpeg
  ./root/envs/t/bin/pip install -q "qwen-tts>=0.1" soundfile pyloudnorm faster-whisper librosa scipy
  touch env.ok
fi

# One file after the other, with pauses: Hugging Face answers 429 when many are asked for at once.
fetch() { # repository folder file...
  local repo="$1" folder="$2" file
  shift 2
  for file in "$@"; do
    [ -s "$folder/$file" ] && continue
    mkdir -p "$(dirname "$folder/$file")"
    curl -sSfL --retry 6 --retry-delay 15 --retry-all-errors \
      "https://huggingface.co/$repo/resolve/main/$file" -o "$folder/$file.part"
    mv "$folder/$file.part" "$folder/$file"
  done
}
QWEN="config.json generation_config.json merges.txt preprocessor_config.json tokenizer_config.json vocab.json model.safetensors
  speech_tokenizer/config.json speech_tokenizer/configuration.json speech_tokenizer/preprocessor_config.json speech_tokenizer/model.safetensors"
# shellcheck disable=SC2086
fetch Qwen/Qwen3-TTS-12Hz-1.7B-Base base $QWEN
fetch Systran/faster-whisper-small whisper config.json tokenizer.json vocabulary.txt model.bin
echo "Ready: $HOME_DIR/root/envs/t/bin/python"
