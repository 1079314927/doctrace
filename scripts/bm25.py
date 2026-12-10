r"""BM25 打分（字面检索）：jieba 分词 + 词频 + 稀有度 + 长度惩罚。

从 p5_bm25.py 里抽出来的独立模块。那份把 BM25 和评测写在一起，chain 只要打分这一步。

和向量检索的分工：
  向量   —— 懂意思，但「覆盖」和「覆盖」这种字面撞车它不敏感
  BM25  —— 只认字，但指得准
两套分各自 min-max 归一化后按 alpha 加权，alpha=0.5 是实测最稳的（docA 30 题 Top1 80%）。
"""

from __future__ import annotations

import math

import jieba
import numpy as np

B = 0.75   # 长度惩罚系数：块越长，分越低
K1 = 1.5   # 词频饱和点：同一个词出现太多次，加分会越来越小


def tokenize(text: str) -> list[str]:
    return [w for w in jieba.lcut(text) if w.strip()]


def build_index(docs: list[list[str]]) -> dict:
    total = len(docs)
    df: dict[str, int] = {}
    for tokens in docs:
        for term in set(tokens):
            df[term] = df.get(term, 0) + 1
    idf = {term: math.log((total - n + 0.5) / (n + 0.5) + 1) for term, n in df.items()}
    avgdl = sum(len(tokens) for tokens in docs) / total
    tf_list: list[dict[str, int]] = []
    for tokens in docs:
        tf: dict[str, int] = {}
        for term in tokens:
            tf[term] = tf.get(term, 0) + 1
        tf_list.append(tf)
    return {"idf": idf, "avgdl": avgdl, "tf": tf_list, "len": [len(t) for t in docs]}


def scores(index: dict, query: list[str]) -> np.ndarray:
    out = np.zeros(len(index["tf"]), dtype=np.float32)
    avgdl = index["avgdl"]
    for i, (tf, dl) in enumerate(zip(index["tf"], index["len"])):
        s = 0.0
        for term in query:
            weight = index["idf"].get(term)
            if weight is None:
                continue
            freq = tf.get(term, 0)
            if freq == 0:
                continue
            s += weight * freq * (K1 + 1) / (freq + K1 * (1 - B + B * dl / avgdl))
        out[i] = s
    return out


def minmax(values: np.ndarray) -> np.ndarray:
    """压到 0~1：这批分里最小的当 0、最大的当 1，其余按比例。"""
    low, high = float(values.min()), float(values.max())
    if high - low < 1e-9:
        return np.zeros_like(values)
    return (values - low) / (high - low)
