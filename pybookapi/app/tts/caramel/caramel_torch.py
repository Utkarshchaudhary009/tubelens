"""Caramel-2: text to speech with PyTorch (CPU / CUDA), a port of the MLX implementation.

The model architecture, weights and prompts are identical to caramel.py;
only the MLX ops were rewritten in PyTorch so it runs off Apple Silicon.
"""

import argparse
import json
import math
import re
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pyloudnorm as pyln
import soundfile as sf
import torch
import torch.nn.functional as F
from safetensors.torch import load_file
from scipy import ndimage, signal
from tokenizers import Tokenizer
from torch import nn

ROOT = Path(__file__).resolve().parent
WEIGHTS = ROOT if (ROOT / "model.safetensors").exists() else ROOT / "weights"
OUT_DIR = ROOT / "generations"
VOICES = ("caramel-2-female", "caramel-2-male")
STYLES = {
    "normal": "",
    "thinking": "thoughtful and warm, speaking clearly with little pauses",
    "happy": "warm, smiling, cheerful tone",
    "excited": "joyful, warm and animated, speaking clearly at an easy pace",
    "serious": "serious, lower pitched, slow and restrained",
    "shout": "shouting loudly, projecting the voice over a long distance",
}
SCHEDULES = {
    "cosine125_180": ("cosine", 1.25, 1.80),
    "cosine130_185": ("cosine", 1.30, 1.85),
    "linear120_185": ("linear", 1.20, 1.85),
    "flat125": ("flat", 1.25, 1.25),
}
SAMPLE_RATE = 48000

BOS_ID = 1
AUDIO_START_ID = 101
PAUSE_TOKENS = {"<p:200>": 73442, "<p:500>": 73443, "<p:900>": 73444}
PAUSE_RE = re.compile("(" + "|".join(map(re.escape, PAUSE_TOKENS)) + ")")

DTYPE = torch.bfloat16


# ---------------------------------------------------------------------------
# Tokenizer
# ---------------------------------------------------------------------------

class CaramelTokenizer:
    def __init__(self, path: Path):
        self._tok = Tokenizer.from_file(str(path))

    def encode(self, text: str) -> list[int]:
        text = re.sub(r"\s+", " ", text.strip())
        if not text:
            raise ValueError("Input text cannot be empty.")
        ids = [BOS_ID]
        for chunk in PAUSE_RE.split(text):
            if chunk in PAUSE_TOKENS:
                ids.append(PAUSE_TOKENS[chunk])
            elif chunk.strip():
                ids.extend(self._tok.encode(chunk.strip(), add_special_tokens=False).ids)
        return ids


# ---------------------------------------------------------------------------
# Caramel-2 Transformer Backbone (PyTorch port)
# ---------------------------------------------------------------------------

def _rotate_half(x: torch.Tensor) -> torch.Tensor:
    half = x.shape[-1] // 2
    return torch.cat([-x[..., half:], x[..., :half]], dim=-1)


def _apply_rope(q: torch.Tensor, k: torch.Tensor, cos: torch.Tensor, sin: torch.Tensor):
    dtype = q.dtype
    if cos.dim() == 2:
        cos, sin = cos[None, None], sin[None, None]
    qf, kf = q.float(), k.float()
    q_out = (qf * cos + _rotate_half(qf) * sin).to(dtype)
    k_out = (kf * cos + _rotate_half(kf) * sin).to(dtype)
    return q_out, k_out


class RotaryTable:
    def __init__(self, head_dim: int, theta: float, max_pos: int, orig_max_pos: int,
                 short_factor: list[float], long_factor: list[float], cache_len: int):
        scale = max_pos / orig_max_pos
        factor = math.sqrt(1.0 + math.log(scale) / math.log(orig_max_pos))
        inv_freq = 1.0 / (theta ** (np.arange(0, head_dim, 2, dtype=np.float32) / head_dim))
        ext = np.array(long_factor if max_pos > orig_max_pos else short_factor, dtype=np.float32)
        freqs = np.outer(np.arange(cache_len, dtype=np.float32), 1.0 / ext) * inv_freq
        angles = np.concatenate([freqs, freqs], axis=-1)
        self.cos = torch.tensor(np.cos(angles) * factor, dtype=torch.float32)
        self.sin = torch.tensor(np.sin(angles) * factor, dtype=torch.float32)

    def slice(self, length: int, offset: int = 0) -> tuple[torch.Tensor, torch.Tensor]:
        return self.cos[offset:offset + length], self.sin[offset:offset + length]

    def at(self, pos: int) -> tuple[torch.Tensor, torch.Tensor]:
        return self.cos[pos][None, None, None, :], self.sin[pos][None, None, None, :]


class Attention(nn.Module):
    def __init__(self, hidden: int, heads: int, kv_heads: int, head_dim: int):
        super().__init__()
        self.heads = heads
        self.kv_heads = kv_heads
        self.head_dim = head_dim
        self.q_dim = heads * head_dim
        self.kv_dim = kv_heads * head_dim
        self.scale = head_dim ** -0.5
        self.qkv_proj = nn.Linear(hidden, self.q_dim + 2 * self.kv_dim, bias=False, device="meta")
        self.o_proj = nn.Linear(self.q_dim, hidden, bias=False, device="meta")

    def _expand(self, t: torch.Tensor) -> torch.Tensor:
        if self.kv_heads == self.heads:
            return t
        return t.repeat_interleave(self.heads // self.kv_heads, dim=1)

    def forward(self, x: torch.Tensor, rope: tuple[torch.Tensor, torch.Tensor] | None, causal: bool,
                past_kv: tuple[torch.Tensor, torch.Tensor] | None = None):
        B, L, _ = x.shape
        q, k, v = torch.split(self.qkv_proj(x), [self.q_dim, self.kv_dim, self.kv_dim], dim=-1)
        q = q.view(B, L, self.heads, self.head_dim).transpose(1, 2)
        k = k.view(B, L, self.kv_heads, self.head_dim).transpose(1, 2)
        v = v.view(B, L, self.kv_heads, self.head_dim).transpose(1, 2)
        if rope is not None:
            q, k = _apply_rope(q, k, *rope)
        past_len = 0
        if past_kv is not None:
            past_len = past_kv[0].shape[2]
            k = torch.cat([past_kv[0], k], dim=2)
            v = torch.cat([past_kv[1], v], dim=2)
        mask = None
        if causal and (L > 1 or past_kv is not None):
            S = k.shape[2]
            qi = torch.arange(L).unsqueeze(1) + past_len
            kj = torch.arange(S).unsqueeze(0)
            mask = torch.where(kj <= qi, 0.0, -1e9).to(q.dtype)[None, None]
        out = F.scaled_dot_product_attention(q, self._expand(k), self._expand(v), attn_mask=mask, scale=self.scale)
        return self.o_proj(out.transpose(1, 2).reshape(B, L, self.q_dim)), (k, v)

    def step(self, x: torch.Tensor, rope: tuple[torch.Tensor, torch.Tensor] | None,
             kc: torch.Tensor, vc: torch.Tensor, pos: int, mask: torch.Tensor):
        B = x.shape[0]
        q, k, v = torch.split(self.qkv_proj(x), [self.q_dim, self.kv_dim, self.kv_dim], dim=-1)
        q = q.view(B, 1, self.heads, self.head_dim).transpose(1, 2)
        k = k.view(B, 1, self.kv_heads, self.head_dim).transpose(1, 2)
        v = v.view(B, 1, self.kv_heads, self.head_dim).transpose(1, 2)
        if rope is not None:
            q, k = _apply_rope(q, k, *rope)
        idx = torch.arange(kc.shape[2])[None, None, :, None]
        w = idx == pos
        kc = torch.where(w, k, kc)
        vc = torch.where(w, v, vc)
        out = F.scaled_dot_product_attention(q, self._expand(kc), self._expand(vc), attn_mask=mask, scale=self.scale)
        return self.o_proj(out.transpose(1, 2).reshape(B, 1, self.q_dim)), kc, vc


class SwiGLU(nn.Module):
    def __init__(self, hidden: int, intermediate: int):
        super().__init__()
        self.intermediate = intermediate
        self.gate_up_proj = nn.Linear(hidden, 2 * intermediate, bias=False, device="meta")
        self.down_proj = nn.Linear(intermediate, hidden, bias=False, device="meta")

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        g, u = torch.split(self.gate_up_proj(x), [self.intermediate, self.intermediate], dim=-1)
        return self.down_proj(F.silu(g) * u)


class RMSNorm(nn.Module):
    def __init__(self, dim: int, eps: float):
        super().__init__()
        self.eps = eps
        self.weight = nn.Parameter(torch.empty(dim, device="meta"))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        xf = x.float()
        y = xf * torch.rsqrt(xf.pow(2).mean(dim=-1, keepdim=True) + self.eps) * self.weight.float()
        return y.to(x.dtype)


class TransformerBlock(nn.Module):
    def __init__(self, hidden: int, intermediate: int, heads: int, kv_heads: int, head_dim: int, eps: float):
        super().__init__()
        self.self_attn = Attention(hidden, heads, kv_heads, head_dim)
        self.mlp = SwiGLU(hidden, intermediate)
        self.input_layernorm = RMSNorm(hidden, eps)
        self.post_attention_layernorm = RMSNorm(hidden, eps)

    def forward(self, x, rope, causal, past_kv=None):
        h, kv = self.self_attn(self.input_layernorm(x), rope, causal, past_kv)
        x = x + h
        return x + self.mlp(self.post_attention_layernorm(x)), kv

    def step(self, x, rope, kc, vc, pos, mask):
        h, kc, vc = self.self_attn.step(self.input_layernorm(x), rope, kc, vc, pos, mask)
        x = x + h
        return x + self.mlp(self.post_attention_layernorm(x)), kc, vc


class TransformerStack(nn.Module):
    def __init__(self, hidden: int, intermediate: int, layers: int, heads: int, kv_heads: int,
                 head_dim: int, eps: float, vocab_size: int = 0, rope: RotaryTable | None = None):
        super().__init__()
        if vocab_size > 0:
            self.embed_tokens = nn.Embedding(vocab_size, hidden, device="meta")
        self.layers = nn.ModuleList([TransformerBlock(hidden, intermediate, heads, kv_heads, head_dim, eps)
                                     for _ in range(layers)])
        self.norm = RMSNorm(hidden, eps)
        self._rope = rope

    def forward(self, x, causal: bool = True, past_kvs=None, pos_offset: int = 0):
        rope = self._rope.slice(x.shape[1], pos_offset) if self._rope is not None else None
        kvs = []
        for i, layer in enumerate(self.layers):
            past = (past_kvs[0][i], past_kvs[1][i]) if past_kvs is not None else None
            x, kv = layer(x, rope, causal, past)
            kvs.append(kv)
        return self.norm(x), kvs

    def step(self, x, kcs, vcs, pos: int, mask):
        rope = self._rope.at(pos) if self._rope is not None else None
        nks, nvs = [], []
        for i, layer in enumerate(self.layers):
            x, kc, vc = layer.step(x, rope, kcs[i], vcs[i], pos, mask)
            nks.append(kc)
            nvs.append(vc)
        return self.norm(x), nks, nvs


class BottleneckQuantizer(nn.Module):
    def __init__(self, dim: int, latent_dim: int, scale: int):
        super().__init__()
        self.scale = float(scale)
        self.in_proj = nn.Linear(dim, latent_dim, bias=True, device="meta")
        self.out_proj = nn.Linear(latent_dim, dim, bias=True, device="meta")

    def forward(self, x):
        h = torch.tanh(self.in_proj(x))
        return self.out_proj(torch.round(h * self.scale) / self.scale)


class PatchEncoder(nn.Module):
    def __init__(self, cfg: dict, kv_heads: int, eps: float, rope: RotaryTable, feat_dim: int):
        super().__init__()
        h = cfg["hidden_size"]
        self.register_buffer("special_token", torch.zeros(1, 1, 1, h), persistent=True)
        self.in_proj = nn.Linear(feat_dim, h, bias=True, device="meta")
        self.encoder = TransformerStack(h, cfg["intermediate_size"], cfg["num_layers"],
                                        cfg["num_heads"], kv_heads, cfg["head_dim"], eps, rope=rope)

    def forward(self, x):
        B, T, P, _ = x.shape
        h = self.in_proj(x)
        cls = self.special_token.to(h.dtype).expand(B, T, 1, h.shape[-1])
        out, _ = self.encoder(torch.cat([cls, h], dim=2).reshape(B * T, P + 1, h.shape[-1]), causal=False)
        return out[:, 0, :].reshape(B, T, -1)


class TimeMLP(nn.Module):
    def __init__(self, dim: int):
        super().__init__()
        self.linear_1 = nn.Linear(dim, dim, bias=True, device="meta")
        self.linear_2 = nn.Linear(dim, dim, bias=True, device="meta")

    def forward(self, x):
        return self.linear_2(F.silu(self.linear_1(x)))


class FlowEstimator(nn.Module):
    def __init__(self, cfg: dict, kv_heads: int, eps: float, rope: RotaryTable, feat_dim: int):
        super().__init__()
        h = cfg["hidden_size"]
        self.hidden = h
        self.in_proj = nn.Linear(feat_dim, h, bias=True, device="meta")
        self.cond_proj = nn.Linear(feat_dim, h, bias=True, device="meta")
        self.out_proj = nn.Linear(h, feat_dim, bias=True, device="meta")
        self.time_mlp = TimeMLP(h)
        self.delta_time_mlp = TimeMLP(h)
        self.decoder = TransformerStack(h, cfg["intermediate_size"], cfg["num_layers"],
                                        cfg["num_heads"], kv_heads, cfg["head_dim"], eps, rope=rope)
        half = h // 2
        freq = np.exp(np.arange(half, dtype=np.float32) * -(math.log(10000.0) / (half - 1)))
        self._half_freq = torch.tensor(freq, dtype=torch.float32)

    def _sin_emb(self, val: float) -> torch.Tensor:
        ang = 1000.0 * float(val) * self._half_freq
        return torch.cat([torch.sin(ang), torch.cos(ang)])[None, :].to(DTYPE)

    def time_table(self, t_span: np.ndarray) -> torch.Tensor:
        dt0 = self.delta_time_mlp(self._sin_emb(0.0))
        table = torch.stack([self.time_mlp(self._sin_emb(float(t))) + dt0 for t in t_span[:-1]], dim=0)
        return table[:, :, None, :].contiguous()

    def velocity(self, x, both_mu, t_emb, both_cond):
        xp = self.in_proj(x)
        seq = torch.cat([
            both_mu,
            t_emb.expand(both_mu.shape[0], 1, self.hidden),
            both_cond,
            torch.cat([xp, xp], dim=0),
        ], dim=1)
        hidden, _ = self.decoder(seq, causal=False)
        return self.out_proj(hidden[:, both_cond.shape[1] + both_mu.shape[1] + 1:, :])


class CaramelAcousticModel(nn.Module):
    def __init__(self, cfg: dict):
        super().__init__()
        b = cfg["backbone"]
        lm_rope = RotaryTable(b["head_dim"], b["rope_theta"], b["max_pos"], b["rope_orig_max_pos"],
                              b["rope_short_factor"], b["rope_long_factor"], cfg["max_length"])
        local_rope = RotaryTable(cfg["flow"]["head_dim"], b["rope_theta"], b["max_pos"], b["rope_orig_max_pos"],
                                 b["rope_short_factor"], b["rope_long_factor"], 64)
        self.base_lm = TransformerStack(b["hidden_size"], b["intermediate_size"], b["num_layers"],
                                        b["num_heads"], b["num_kv_heads"], b["head_dim"], b["rms_eps"],
                                        vocab_size=b["vocab_size"], rope=lm_rope)
        self.residual_lm = TransformerStack(b["hidden_size"], b["intermediate_size"], b["residual_layers"],
                                            b["num_heads"], b["num_kv_heads"], b["head_dim"], b["rms_eps"],
                                            rope=None if b["residual_no_rope"] else lm_rope)
        self.feat_encoder = PatchEncoder(cfg["encoder"], b["num_kv_heads"], b["rms_eps"], local_rope, cfg["feat_dim"])
        self.estimator = FlowEstimator(cfg["flow"], b["num_kv_heads"], b["rms_eps"], local_rope, cfg["feat_dim"])
        self.fsq_layer = BottleneckQuantizer(b["hidden_size"], cfg["fsq_dim"], cfg["fsq_scale"])
        self.enc_to_lm_proj = nn.Linear(cfg["encoder"]["hidden_size"], b["hidden_size"], bias=True, device="meta")
        self.lm_to_dit_proj = nn.Linear(b["hidden_size"], cfg["flow"]["hidden_size"], bias=True, device="meta")
        self.res_to_dit_proj = nn.Linear(b["hidden_size"], cfg["flow"]["hidden_size"], bias=True, device="meta")
        self.fusion_concat_proj = nn.Linear(b["hidden_size"] * 2, b["hidden_size"], bias=True, device="meta")
        self.stop_proj = nn.Linear(b["hidden_size"], b["hidden_size"], bias=True, device="meta")
        self.stop_head = nn.Linear(b["hidden_size"], 2, bias=False, device="meta")

    def load_checkpoint(self, path: Path, dtype: torch.dtype = DTYPE) -> None:
        raw = load_file(str(path))
        renamed = {(k[len("feat_decoder."):] if k.startswith("feat_decoder.estimator.") else k): v.to(dtype)
                   for k, v in raw.items()}
        del raw
        fused = {}
        consumed = set()
        for k in list(renamed.keys()):
            if k in consumed:
                continue
            if k.endswith(".self_attn.q_proj.weight"):
                pre = k[:-len("q_proj.weight")]
                qk, kk, vk = pre + "q_proj.weight", pre + "k_proj.weight", pre + "v_proj.weight"
                fused[pre + "qkv_proj.weight"] = torch.cat([renamed[qk], renamed[kk], renamed[vk]], dim=0)
                consumed.update((qk, kk, vk))
            elif k.endswith(".mlp.gate_proj.weight"):
                pre = k[:-len("gate_proj.weight")]
                gk, uk = pre + "gate_proj.weight", pre + "up_proj.weight"
                fused[pre + "gate_up_proj.weight"] = torch.cat([renamed[gk], renamed[uk]], dim=0)
                consumed.update((gk, uk))
            elif not k.endswith((".self_attn.k_proj.weight", ".self_attn.v_proj.weight", ".mlp.up_proj.weight")):
                fused[k] = renamed[k]
        self.load_state_dict(fused, strict=True, assign=True)
        self.to(dtype)


# ---------------------------------------------------------------------------
# Caramel-2 Audio Vocoder (PyTorch port)
# ---------------------------------------------------------------------------

def _snake(x: torch.Tensor, a: torch.Tensor) -> torch.Tensor:
    s = torch.sin(a * x)
    return x + (1.0 / (a + 1e-9)) * (s * s)


def _cconv(x: torch.Tensor, w: torch.Tensor, b: torch.Tensor, pad: int, dil: int = 1, groups: int = 1) -> torch.Tensor:
    if pad > 0:
        x = F.pad(x, (pad, 0))
    return F.conv1d(x, w, b, stride=1, padding=0, dilation=dil, groups=groups)


class CaramelVocoder:
    def __init__(self, path: Path, rates: list[int]):
        sd = {k: v.float() for k, v in load_file(str(path)).items()}
        self.rates = rates
        self.in0_w = sd["in0.w"].permute(0, 2, 1).contiguous()
        self.in0_b = sd["in0.b"]
        self.in0_g = int(sd["in0.w"].shape[0])
        self.in1_w = sd["in1.w"].permute(0, 2, 1).contiguous()
        self.in1_b = sd["in1.b"]
        self.blocks = []
        for bi, stride in enumerate(rates):
            bp = f"b{bi}"
            pad = math.ceil(stride / 2)
            rus = []
            for ri, dil in enumerate((1, 3, 9)):
                rp = f"{bp}.r{ri}"
                rus.append((sd[f"{rp}.a0"].reshape(1, -1, 1), sd[f"{rp}.w1"].permute(0, 2, 1).contiguous(),
                            sd[f"{rp}.b1"], int(sd[f"{rp}.w1"].shape[0]), dil, 6 * dil,
                            sd[f"{rp}.a2"].reshape(1, -1, 1), sd[f"{rp}.w3"].permute(0, 2, 1).contiguous(),
                            sd[f"{rp}.b3"]))
            self.blocks.append((sd[f"{bp}.sr_scale"].reshape(1, -1, 1), sd[f"{bp}.sr_bias"].reshape(1, -1, 1),
                                sd[f"{bp}.up_a"].reshape(1, -1, 1), sd[f"{bp}.up_w"].permute(2, 0, 1).contiguous(),
                                sd[f"{bp}.up_b"], stride, pad * 2 - (stride % 2), rus))
        self.out_a = sd["out.a"].reshape(1, -1, 1)
        self.out_w = sd["out.w"].permute(0, 2, 1).contiguous()
        self.out_b = sd["out.b"]

    def decode(self, latents: torch.Tensor, state: dict | None = None) -> np.ndarray:
        """Decode a full utterance or carry convolution history between live chunks."""

        def causal(key, x, w, b, pad, groups=1, dil=1):
            if state is not None:
                if key in state:
                    x = torch.cat([state[key], x], dim=2)
                else:
                    x = F.pad(x, (pad, 0))
                state[key] = x[:, :, -pad:].contiguous()
                pad = 0
            return _cconv(x, w, b, pad=pad, dil=dil, groups=groups)

        x = latents.float().transpose(1, 2).contiguous()
        x = causal("in", x, self.in0_w, self.in0_b, 6, self.in0_g)
        x = _cconv(x, self.in1_w, self.in1_b, pad=0)
        for i, (sr_s, sr_b, up_a, up_w, up_b, stride, trim, rus) in enumerate(self.blocks):
            x = _snake(x * sr_s + sr_b, up_a)
            x = F.conv_transpose1d(x, up_w, stride=stride, padding=0)
            if state is not None and trim:
                tail = x[:, :, -trim:]
                x = x[:, :, :-trim]
                if i in state:
                    x = torch.cat([x[:, :, :trim] + state[i], x[:, :, trim:]], dim=2)
                state[i] = tail
            elif trim:
                x = x[:, :, :-trim]
            x = x + up_b.view(1, -1, 1)
            for j, (a0, w1, b1, g1, dil, pad, a2, w3, b3) in enumerate(rus):
                y = causal((i, j), _snake(x, a0), w1, b1, pad, g1, dil)
                x = x + _cconv(_snake(y, a2), w3, b3, pad=0)
        x = torch.tanh(causal("out", _snake(x, self.out_a), self.out_w, self.out_b, 6))
        return x[0, 0].numpy().astype(np.float32)


# ---------------------------------------------------------------------------
# Output Voice Conditioning & Loudness Mastering
# ---------------------------------------------------------------------------

def _master_audio(audio: np.ndarray, rate: int = SAMPLE_RATE, target_lufs: float = -16.0) -> np.ndarray:
    x = np.asarray(audio, dtype=np.float64)
    if np.max(np.abs(x)) < 0.001:
        return x.astype(np.float32)

    sos = signal.butter(2, 72, btype="highpass", fs=rate, output="sos")
    y = signal.sosfilt(sos, x)
    w = 2.0 * math.pi * 2700.0 / rate
    a = 10.0 ** (1.0 / 40.0)
    alpha = math.sin(w) / 1.6
    mid = -2.0 * math.cos(w)
    y = signal.lfilter([1.0 + alpha * a, mid, 1.0 - alpha * a],
                       [1.0 + alpha / a, mid, 1.0 - alpha / a], y)

    ffmpeg = shutil.which("ffmpeg") or ("/opt/homebrew/bin/ffmpeg" if Path("/opt/homebrew/bin/ffmpeg").exists() else None)
    if ffmpeg:
        scale = min(1.0, 0.80 / max(float(np.max(np.abs(y))), 1e-9))
        fmt = ["-f", "f32le", "-ar", str(rate), "-ac", "1"]
        ff = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error"]
        try:
            enc = subprocess.check_output(
                ff + fmt + ["-i", "-", "-c:a", "libopus", "-application", "voip", "-b:a", "48k",
                            "-frame_duration", "20", "-vbr", "on", "-f", "ogg", "-"],
                input=(y * scale).astype("<f4").tobytes(),
            )
            dec = subprocess.check_output(ff + ["-f", "ogg", "-c:a", "libopus", "-i", "-"] + fmt + ["-"], input=enc)
            y = np.frombuffer(dec, "<f4").astype(np.float64)[:len(y)] / scale
        except Exception as exc:  # noqa: BLE001 - optional conditioning step, keep going
            print(f"warning: ffmpeg voice conditioning skipped ({exc})", flush=True)

    padded = np.pad(y, (0, max(0, round(rate * 0.4) - len(y))))
    with np.errstate(divide="ignore", invalid="ignore"):
        before = float(pyln.Meter(rate).integrated_loudness(padded))
    gain = min(24.0, target_lufs - before) if (np.isfinite(before) and before > -55.0) else 0.0
    size = rate // 1000
    peaks = np.maximum.reduceat(np.abs(y), np.arange(0, len(y), size))
    ceiling = 10.0 ** (-1.35 / 20.0)
    out = y
    for _ in range(3):
        factor = 10.0 ** (gain / 20.0)
        trim = np.minimum(0.0, 20.0 * np.log10(ceiling / np.maximum(peaks * factor, 1e-9)))
        if trim.min() < 0.0:
            held = ndimage.minimum_filter1d(trim, 45, origin=10, mode="nearest")
            smooth = ndimage.gaussian_filter1d(held, 4, truncate=2.5, mode="nearest")
            env = np.interp(np.arange(len(y)) / size, np.arange(len(smooth)), smooth)
            out = y * (10.0 ** ((gain + env) / 20.0))
        else:
            out = y * factor
        out_pad = np.pad(out, (0, max(0, round(rate * 0.4) - len(out))))
        with np.errstate(divide="ignore", invalid="ignore"):
            after = float(pyln.Meter(rate).integrated_loudness(out_pad))
        if not np.isfinite(after) or not np.isfinite(before) or before <= -55.0 or gain >= 24.0 or (target_lufs - after) < 0.06:
            break
        gain = min(24.0, gain + target_lufs - after)
    peak = float(np.max(np.abs(out)))
    if peak > ceiling:
        out = out * (ceiling / peak)
    return out.astype(np.float32)


# ---------------------------------------------------------------------------
# High-Level Caramel-2 Engine
# ---------------------------------------------------------------------------

def _guidance_schedule(n_steps: int, name: str = "cosine125_180") -> tuple[np.ndarray, np.ndarray, int]:
    kind, lo, hi = SCHEDULES[name]
    t = np.linspace(1.0, 0.0, n_steps + 1, dtype=np.float32)
    t = t + (np.cos(math.pi / 2.0 * t) - 1.0 + t)
    zero = max(1, int((n_steps + 1) * 0.04))
    w = [0.0] * zero
    for i in range(n_steps - zero):
        u = i / max(1, n_steps - zero - 1)
        if kind == "cosine":
            u = (1.0 - math.cos(math.pi * u)) / 2.0
        elif kind == "flat":
            u = 0.0
        w.append(lo + (hi - lo) * u)
    return t, np.array(w, dtype=np.float32), zero


def _score_candidates(candidates: list, ref_feat: np.ndarray, sr: int = SAMPLE_RATE) -> int:
    """Rank batched candidates by single-voice clarity, clean pauses, speaker match, and pace consensus."""
    if len(candidates) == 1:
        return 0

    if ref_feat.ndim == 1:
        ref_vec = ref_feat.astype(np.float32)
    else:
        ref_flat = ref_feat.reshape(-1, ref_feat.shape[-1]).astype(np.float32)
        ref_norms = np.linalg.norm(ref_flat, axis=1)
        ref_vec = ref_flat[ref_norms >= np.percentile(ref_norms, 25)].mean(axis=0)
    ref_vec = ref_vec / (np.linalg.norm(ref_vec) + 1e-8)

    sos_voice = signal.butter(3, [80.0, 3400.0], btype="bandpass", fs=sr, output="sos")
    sos_mid = signal.butter(3, [150.0, 3400.0], btype="bandpass", fs=sr, output="sos")
    win, hop, nfft = int(0.030 * sr), int(0.010 * sr), 4096
    lag_lo, lag_hi, fry_lag = int(sr / 400), int(sr / 65), int(sr / 79)

    clean_durs = [len(w) / sr for _, w, stopped in candidates if stopped]
    all_durs = [len(w) / sr for _, w, _ in candidates]
    med_dur = float(np.median(clean_durs if clean_durs else all_durs))

    best_idx, best_score = 0, -1e9
    for idx, (patches_np, wav, stopped) in enumerate(candidates):
        dur = len(wav) / sr
        if len(wav) < win * 4:
            continue

        band = signal.sosfilt(sos_voice, wav).astype(np.float32)
        n_f = (len(band) - win) // hop + 1
        strides = (band.strides[0] * hop, band.strides[0])
        frames = np.lib.stride_tricks.as_strided(band, shape=(n_f, win), strides=strides)
        frms = np.sqrt(np.mean(frames * frames, axis=1))
        p90 = float(np.percentile(frms, 90)) + 1e-8
        voiced = frames[frms > max(0.012, 0.25 * p90)]
        if len(voiced) >= 4:
            v = voiced - voiced.mean(axis=1, keepdims=True)
            spec = np.fft.rfft(v, n=nfft, axis=1)
            ac = np.fft.irfft(spec.real * spec.real + spec.imag * spec.imag, n=nfft, axis=1)
            e0 = ac[:, 0:1] + 1e-8
            r_win = ac[:, lag_lo:lag_hi] / e0
            peaks = r_win.max(axis=1)
            peak_lags = r_win.argmax(axis=1) + lag_lo
            hnr = float(np.median(peaks))
            fry_frac = float(np.mean(peak_lags > fry_lag))
        else:
            hnr, fry_frac = 0.0, 1.0

        mid = signal.sosfilt(sos_mid, wav).astype(np.float32)
        m_frames = np.lib.stride_tricks.as_strided(mid, shape=(n_f, win), strides=(mid.strides[0] * hop, mid.strides[0]))
        mrms = np.sqrt(np.mean(m_frames * m_frames, axis=1))
        inner = mrms[15:-15] if len(mrms) > 40 else mrms
        mp90 = float(np.percentile(inner, 90)) + 1e-8
        quiet = inner[inner <= np.percentile(inner, 35)]
        bleed = float(np.percentile(quiet, 75)) / mp90 if len(quiet) else 0.0
        bleed_pen = max(0.0, bleed - 0.03)

        flat = patches_np.reshape(-1, patches_np.shape[-1]).astype(np.float32)
        norms = np.linalg.norm(flat, axis=1)
        active = flat[norms >= np.percentile(norms, 25)] if len(flat) > 4 else flat
        cand_vec = active.mean(axis=0)
        sim = float(np.dot(cand_vec, ref_vec) / (np.linalg.norm(cand_vec) + 1e-8))

        dur_dev = abs(dur - med_dur) / max(med_dur, 1.0)
        stop_pen = 0.0 if stopped else 3.5

        score = 2.6 * hnr - 2.2 * fry_frac - 3.5 * bleed_pen + 1.6 * sim - 2.2 * dur_dev - stop_pen
        if score > best_score:
            best_score, best_idx = score, idx

    return best_idx


class CaramelEngine:
    def __init__(self, weights_dir: Path = WEIGHTS, dtype: torch.dtype = DTYPE, threads: int | None = None):
        global DTYPE
        DTYPE = dtype
        if threads:
            torch.set_num_threads(int(threads))
        self.dtype = dtype
        weights_dir = Path(weights_dir)

        self.cfg = json.loads((weights_dir / "config.json").read_text())
        self.patch_size = int(self.cfg["patch_size"])
        self.feat_dim = int(self.cfg["feat_dim"])
        self.max_length = int(self.cfg["max_length"])

        self.tokenizer = CaramelTokenizer(weights_dir / "tokenizer.json")
        raw_voices = load_file(str(weights_dir / "voices.safetensors"))
        self.voices: dict[str, dict[str, object]] = {
            v: {
                "bk": raw_voices[f"{v}.bk"].to(dtype),
                "bv": raw_voices[f"{v}.bv"].to(dtype),
                "rk": raw_voices[f"{v}.rk"].to(dtype),
                "rv": raw_voices[f"{v}.rv"].to(dtype),
                "vec": raw_voices[f"{v}.vec"].numpy().astype(np.float32),
            }
            for v in VOICES
            if f"{v}.bk" in raw_voices
        }
        self.model = CaramelAcousticModel(self.cfg)
        self.model.load_checkpoint(weights_dir / "model.safetensors", dtype)
        self.model.eval()
        self.vocoder = CaramelVocoder(weights_dir / "vocoder.safetensors", self.cfg["vocoder_rates"])

        self._sched_cache: dict[tuple[int, str], tuple[torch.Tensor, torch.Tensor, torch.Tensor, int]] = {}
        self.timings = {"prefill": 0.0, "flow": 0.0, "ar": 0.0, "vocoder": 0.0, "patches": 0}

    def _get_schedule(self, n_steps: int, schedule: str = "cosine125_180"):
        key = (n_steps, schedule)
        if key not in self._sched_cache:
            t_span, w_np, zero = _guidance_schedule(n_steps, schedule)
            dts = torch.tensor(t_span[:-1] - t_span[1:], dtype=torch.float32)
            ws = torch.tensor(w_np, dtype=torch.float32)
            with torch.no_grad():
                t_embs = self.model.estimator.time_table(t_span)
            self._sched_cache[key] = (dts, ws, t_embs, zero)
        return self._sched_cache[key]

    def _flow_step(self, b: int):
        est = self.model.estimator

        def step(x, both_mu, t_emb, both_cond, w_s, dt_s):
            vel = est.velocity(x, both_mu, t_emb, both_cond)
            pos_v, neg_v = vel[:b], vel[b:]
            pf, nf = pos_v.float().reshape(b, -1), neg_v.float().reshape(b, -1)
            st = (pf * nf).sum(dim=1, keepdim=True) / ((nf * nf).sum(dim=1, keepdim=True) + 1e-8)
            base = (neg_v.float() * st.reshape(b, 1, 1)).to(pos_v.dtype)
            guided = base + (w_s * (pos_v - base).float()).to(pos_v.dtype)
            return x - dt_s.to(x.dtype) * guided

        return step

    def _ar_step(self, cache_len: int):
        m = self.model
        nb, nr = len(m.base_lm.layers), len(m.residual_lm.layers)
        idx = torch.arange(cache_len, dtype=torch.int32)
        zero_val = torch.tensor(0.0, dtype=self.dtype)
        neg_val = torch.tensor(-1e9, dtype=self.dtype)

        def step(lm_h, pred_feat, pos, *caches):
            bk, bv = list(caches[:nb]), list(caches[nb:2 * nb])
            rk, rv = list(caches[2 * nb:2 * nb + nr]), list(caches[2 * nb + nr:])
            stop = torch.argmax(m.stop_head(F.silu(m.stop_proj(lm_h))), dim=-1)
            emb = m.enc_to_lm_proj(m.feat_encoder(pred_feat[:, None, :, :]))
            mask = torch.where(idx <= pos, zero_val, neg_val)[None, None, None, :]
            nlm, nbk, nbv = m.base_lm.step(emb, bk, bv, pos, mask)
            nlm_q = m.fsq_layer(nlm)
            rin = m.fusion_concat_proj(torch.cat([nlm_q, emb], dim=-1))
            nres, nrk, nrv = m.residual_lm.step(rin, rk, rv, pos, mask)
            return (stop, nlm_q[:, 0, :], nres[:, 0, :], *nbk, *nbv, *nrk, *nrv)

        return step

    @torch.no_grad()
    def _prepare_prefix(self, text: str, voice: str, style: str, schedule: str):
        if voice not in self.voices:
            raise ValueError(f"Unknown voice {voice!r}. Choose from: {', '.join(VOICES)}")
        if style not in STYLES:
            raise ValueError(f"Unknown tone {style!r}. Choose from: {', '.join(STYLES)}")
        if schedule not in SCHEDULES:
            raise ValueError(f"Unknown schedule {schedule!r}. Choose from: {', '.join(SCHEDULES)}")

        prompt_text = f"({STYLES[style]}){text}" if STYLES[style] else text
        text_ids = self.tokenizer.encode(prompt_text) + [AUDIO_START_ID]
        v = self.voices[voice]
        ref_prefix_len = int(v["bk"].shape[3])

        prefix_len = ref_prefix_len + len(text_ids)
        cap = min(4096, 6 * (len(text_ids) - 1) + 10)
        cache_len = 512
        while cache_len < prefix_len + cap + 4:
            cache_len *= 2
        cache_len = min(cache_len, self.max_length)
        cap = min(cap, max(1, cache_len - prefix_len - 1))

        m = self.model
        tok = torch.tensor([text_ids], dtype=torch.long)
        text_emb = m.base_lm.embed_tokens(tok)
        enc_out, base_kvs = m.base_lm(text_emb, causal=True, past_kvs=(v["bk"], v["bv"]), pos_offset=ref_prefix_len)
        lm_h = enc_out[:, -1, :]

        res_in = m.fusion_concat_proj(torch.cat([enc_out, torch.zeros_like(enc_out)], dim=-1))
        res_out, res_kvs = m.residual_lm(res_in, causal=True, past_kvs=(v["rk"], v["rv"]), pos_offset=ref_prefix_len)
        res_h = res_out[:, -1, :]

        pad = cache_len - prefix_len
        caches = (
            *[F.pad(kv[0], (0, 0, 0, pad)) for kv in base_kvs],
            *[F.pad(kv[1], (0, 0, 0, pad)) for kv in base_kvs],
            *[F.pad(kv[0], (0, 0, 0, pad)) for kv in res_kvs],
            *[F.pad(kv[1], (0, 0, 0, pad)) for kv in res_kvs],
        )
        prefix_cond = torch.zeros((1, self.patch_size, self.feat_dim), dtype=self.dtype)
        return lm_h, res_h, prefix_cond, caches, prefix_len, cap, cache_len

    @torch.no_grad()
    def _patches(self, text: str, voice: str, seed: int, steps: int, style: str,
                 schedule: str) -> Iterator[torch.Tensor]:
        t0 = time.perf_counter()
        lm_h, res_h, prefix_cond, caches, prefix_len, cap, cache_len = self._prepare_prefix(
            text, voice, style, schedule)
        self.timings["prefill"] += time.perf_counter() - t0
        m = self.model
        g = torch.Generator(device="cpu").manual_seed(int(seed))
        noise = torch.randn((cap, 1, self.patch_size, self.feat_dim), generator=g, dtype=torch.float32).to(self.dtype)
        dts, ws, t_embs, zero = self._get_schedule(steps, schedule)
        flow_step = self._flow_step(1)
        ar_step = self._ar_step(cache_len)

        for i in range(cap):
            tf = time.perf_counter()
            mu = torch.cat([m.lm_to_dit_proj(lm_h), m.res_to_dit_proj(res_h)], dim=-1).reshape(1, 2, -1)
            both_mu = torch.cat([mu, torch.zeros_like(mu)], dim=0)
            cp = m.estimator.cond_proj(prefix_cond)
            both_cond = torch.cat([cp, cp], dim=0)

            x = noise[i]
            for j in range(zero, steps):
                x = flow_step(x, both_mu, t_embs[j], both_cond, ws[j], dts[j])
            pred = x
            self.timings["flow"] += time.perf_counter() - tf

            ta = time.perf_counter()
            out = ar_step(lm_h, pred, prefix_len + i, *caches)
            stop, lm_h, res_h, caches = out[0], out[1], out[2], out[3:]
            prefix_cond = pred
            self.timings["ar"] += time.perf_counter() - ta
            self.timings["patches"] += 1
            yield pred
            if i > 2 and int(stop.item()) == 1:
                break

    @torch.no_grad()
    def _patches_batch(self, text: str, voice: str, seed: int, steps: int, style: str,
                       schedule: str, batch_size: int) -> list:
        b = max(1, min(4, int(batch_size)))
        if b == 1:
            seq = list(self._patches(text, voice, seed, steps, style, schedule))
            return [(torch.cat(seq, dim=1), True)]

        t0 = time.perf_counter()
        lm_h, res_h, prefix_cond, caches, prefix_len, cap, cache_len = self._prepare_prefix(
            text, voice, style, schedule)
        self.timings["prefill"] += time.perf_counter() - t0
        m = self.model
        lm_h = lm_h.repeat(b, 1)
        res_h = res_h.repeat(b, 1)
        prefix_cond = prefix_cond.repeat(b, 1, 1)
        caches = tuple(c.repeat(b, 1, 1, 1) for c in caches)

        noises = []
        for k in range(b):
            g = torch.Generator(device="cpu").manual_seed(int(seed) + k)
            noises.append(torch.randn((cap, 1, self.patch_size, self.feat_dim), generator=g, dtype=torch.float32))
        noise = torch.cat(noises, dim=1).to(self.dtype)

        dts, ws, t_embs, zero = self._get_schedule(steps, schedule)
        flow_step = self._flow_step(b)
        ar_step = self._ar_step(cache_len)

        seqs = [[] for _ in range(b)]
        done = [False] * b
        finish_lens = []
        runaway_cap = cap

        for i in range(cap):
            tf = time.perf_counter()
            mu = torch.cat([m.lm_to_dit_proj(lm_h), m.res_to_dit_proj(res_h)], dim=-1).reshape(b, 2, -1)
            both_mu = torch.cat([mu, torch.zeros_like(mu)], dim=0)
            cp = m.estimator.cond_proj(prefix_cond)
            both_cond = torch.cat([cp, cp], dim=0)

            x = noise[i]
            for j in range(zero, steps):
                x = flow_step(x, both_mu, t_embs[j], both_cond, ws[j], dts[j])
            pred = x
            self.timings["flow"] += time.perf_counter() - tf

            ta = time.perf_counter()
            out = ar_step(lm_h, pred, prefix_len + i, *caches)
            stop, lm_h, res_h, caches = out[0], out[1], out[2], out[3:]
            prefix_cond = pred
            self.timings["ar"] += time.perf_counter() - ta
            self.timings["patches"] += b

            stops = stop.tolist()
            for k in range(b):
                if not done[k]:
                    seqs[k].append(pred[k:k + 1])
                    if i > 2 and int(stops[k]) == 1:
                        done[k] = True
                        finish_lens.append(i + 1)

            if all(done):
                break
            if len(finish_lens) >= (b + 1) // 2:
                runaway_cap = min(cap, int(np.median(finish_lens) * 1.35) + 4)
            if i + 1 >= runaway_cap:
                break

        return [(torch.cat(seqs[k], dim=1), done[k]) for k in range(b)]

    @torch.no_grad()
    def stream(self, text: str, voice: str = VOICES[0]) -> Iterator[np.ndarray]:
        """Yield contiguous mono samples as the model speaks, without writing a file."""
        state = {}
        pending = []
        for patch in self._patches(text, voice, 697, 7, "normal", "cosine125_180"):
            pending.append(patch)
            if len(pending) == 2:
                yield self.vocoder.decode(torch.cat(pending, dim=1), state)
                pending.clear()
        if pending:
            yield self.vocoder.decode(pending[0], state)

    def generate(self, text: str, voice: str = "caramel-2-female", seed: int = 697,
                 steps: int = 16, style: str = "normal", schedule: str = "cosine125_180",
                 output: Path | None = None, best_of: int = 4) -> tuple[Path, float, float]:
        if steps < 2:
            raise ValueError("steps must be at least 2.")
        t0 = time.perf_counter()
        raw_cands = self._patches_batch(text, voice, seed, steps, style, schedule, best_of)
        decoded = []
        tv = time.perf_counter()
        for patches_t, stopped in raw_cands:
            wav = self.vocoder.decode(patches_t)
            decoded.append((patches_t.float().numpy(), wav, stopped))
        self.timings["vocoder"] += time.perf_counter() - tv
        best_idx = _score_candidates(decoded, self.voices[voice]["vec"], SAMPLE_RATE)
        wav = _master_audio(decoded[best_idx][1], SAMPLE_RATE)

        OUT_DIR.mkdir(parents=True, exist_ok=True)
        if output is None:
            name = f"{voice}_{time.strftime('%Y%m%d_%H%M%S')}"
            out_path, take = OUT_DIR / f"{name}.wav", 2
            while out_path.exists():
                out_path, take = OUT_DIR / f"{name}_{take}.wav", take + 1
        else:
            if output.suffix.lower() != ".wav":
                output = output.with_name(output.name + ".wav")
            out_path = output if output.is_absolute() else OUT_DIR / output.name
        out_path.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(out_path), wav, SAMPLE_RATE, subtype="PCM_24")

        elapsed = time.perf_counter() - t0
        duration = len(wav) / SAMPLE_RATE
        return out_path, duration, elapsed


def main():
    parser = argparse.ArgumentParser(description="Caramel-2 speech synthesis with PyTorch (CPU/CUDA port).")
    parser.add_argument("text", help="Text to speak (supports natural punctuation, um/uh, and <p:200>/<p:500>/<p:900>).")
    parser.add_argument("-v", "--voice", choices=VOICES, default="caramel-2-female", help="Voice (default: caramel-2-female).")
    parser.add_argument("--tone", choices=tuple(STYLES), default="normal", help="Delivery tone (default: normal).")
    parser.add_argument("--schedule", choices=tuple(SCHEDULES), default="cosine125_180", help="Guidance schedule.")
    parser.add_argument("-o", "--output", type=Path, help="Output file name, saved inside generations/ (or a full path).")
    parser.add_argument("--seed", type=int, default=697, help="Random seed (default: 697).")
    parser.add_argument("--steps", type=int, default=16, help="Flow steps (default: 16; 10 is faster).")
    parser.add_argument("--best-of", type=int, default=4, choices=(1, 2, 3, 4),
                        help="Parallel candidates to generate and auto-select from (default: 4).")
    parser.add_argument("--dtype", choices=("bfloat16", "float32"), default="bfloat16", help="Compute dtype (default: bfloat16).")
    parser.add_argument("--threads", type=int, default=None, help="CPU threads (default: PyTorch's choice).")
    args = parser.parse_args()

    if not args.text.strip():
        parser.error("there is no text to speak")
    if args.steps < 2:
        parser.error("--steps must be at least 2")
    if not (WEIGHTS / "model.safetensors").exists():
        parser.error(f"the model isn't in {WEIGHTS}. README.md has the download command.")

    dtype = torch.bfloat16 if args.dtype == "bfloat16" else torch.float32
    engine = CaramelEngine(dtype=dtype, threads=args.threads)
    path, duration, elapsed = engine.generate(args.text, voice=args.voice, seed=args.seed, steps=args.steps,
                                              style=args.tone, schedule=args.schedule, output=args.output,
                                              best_of=args.best_of)
    t = engine.timings
    print(f"Saved {path} ({duration:.2f}s audio in {elapsed:.2f}s, {duration / max(elapsed, 1e-9):.2f}x realtime)")
    print(f"  timings: prefill {t['prefill']:.2f}s, flow {t['flow']:.2f}s, ar {t['ar']:.2f}s, "
          f"vocoder {t['vocoder']:.2f}s, patches {t['patches']}")


if __name__ == "__main__":
    main()
