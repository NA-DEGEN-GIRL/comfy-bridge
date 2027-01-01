# Source from the installation root. The user service sets WorkingDirectory.
umask 077
export ROOT="$(pwd -P)"
export WEIGHTS="$ROOT/weights" TMPDIR="$ROOT/scratch"
export PATH="$HOME/.local/bin:$PATH"
export HF_HOME="$ROOT/.private/huggingface"
export HF_HUB_CACHE="$TMPDIR/hub" HF_XET_CACHE="$TMPDIR/xet"
export UV_CACHE_DIR="$TMPDIR/uvcache" UV_LINK_MODE=copy UV_HTTP_TIMEOUT=240
export UV_CONCURRENT_DOWNLOADS=4 UV_CONCURRENT_BUILDS=2
export OMP_NUM_THREADS=16 OPENBLAS_NUM_THREADS=16 MKL_NUM_THREADS=16 NUMEXPR_NUM_THREADS=16
