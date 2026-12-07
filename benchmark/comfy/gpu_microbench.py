"""GPU math throughput on this Mac: the ops a diffusion step is made of, per dtype and framework.

Shapes are a 1 MP image transformer step (4096 tokens, width 3072, MLP 12288, 24 heads x 128).
Prints achieved TFLOPS, so fp16 vs bf16 and PyTorch-MPS vs MLX can be compared, and whether either
reaches the M5's GPU matrix hardware (far above plain shader throughput) shows up as a jump.
Run with any python that has torch and/or mlx; missing frameworks are skipped.
"""
import time

M, K, N = 4096, 3072, 12288          # tokens x width -> MLP
B, H, L, D = 1, 24, 4096, 128        # attention
REPS = 20


def report(name, flops, secs):
    print(f"{name:42s} {secs / REPS * 1e3:8.2f} ms   {flops * REPS / secs / 1e12:6.1f} TFLOPS", flush=True)


def torch_bench():
    try:
        import torch
    except ImportError:
        print("torch: not installed")
        return
    if not torch.backends.mps.is_available():
        print("torch: no MPS")
        return
    print(f"torch {torch.__version__} (MPS)")
    dev = "mps"
    for dt in (torch.float16, torch.bfloat16, torch.float32):
        a = torch.randn(M, K, device=dev, dtype=dt)
        w = torch.randn(K, N, device=dev, dtype=dt)
        for _ in range(3):
            a @ w
        torch.mps.synchronize()
        t = time.perf_counter()
        for _ in range(REPS):
            a @ w
        torch.mps.synchronize()
        report(f"  matmul {M}x{K}x{N} {str(dt)[6:]}", 2 * M * K * N, time.perf_counter() - t)
    import torch.nn.functional as F
    for dt in (torch.float16, torch.bfloat16):
        q, k, v = (torch.randn(B, H, L, D, device=dev, dtype=dt) for _ in range(3))
        for _ in range(3):
            F.scaled_dot_product_attention(q, k, v)
        torch.mps.synchronize()
        t = time.perf_counter()
        for _ in range(REPS):
            F.scaled_dot_product_attention(q, k, v)
        torch.mps.synchronize()
        report(f"  sdpa {B}x{H}x{L}x{D} {str(dt)[6:]}", 4 * B * H * L * L * D, time.perf_counter() - t)


def mlx_bench():
    try:
        import mlx.core as mx
    except ImportError:
        print("mlx: not installed")
        return
    print(f"mlx {mx.__version__}")
    for dt in (mx.float16, mx.bfloat16, mx.float32):
        a = mx.random.normal((M, K)).astype(dt)
        w = mx.random.normal((K, N)).astype(dt)
        mx.eval(a, w)
        for _ in range(3):
            mx.eval(a @ w)
        t = time.perf_counter()
        for _ in range(REPS):
            mx.eval(a @ w)
        report(f"  matmul {M}x{K}x{N} {dt}", 2 * M * K * N, time.perf_counter() - t)
    for dt in (mx.float16, mx.bfloat16):
        q, k, v = (mx.random.normal((B, H, L, D)).astype(dt) for _ in range(3))
        mx.eval(q, k, v)
        f = lambda: mx.fast.scaled_dot_product_attention(q, k, v, scale=D ** -0.5)
        for _ in range(3):
            mx.eval(f())
        t = time.perf_counter()
        for _ in range(REPS):
            mx.eval(f())
        report(f"  sdpa {B}x{H}x{L}x{D} {dt}", 4 * B * H * L * L * D, time.perf_counter() - t)


if __name__ == "__main__":
    torch_bench()
    mlx_bench()
