#!/usr/bin/env python3
"""
Сводный отчёт по потреблению CPU/RAM подами Kubernetes и рекомендациям по ResourceQuota.

Источник данных — выгрузка из Prometheus (vip_pods_avg_usage.csv, без заголовка):
    namespace, pod, avg_cpu_cores, avg_mem_mib

Запуск:  python3 build_report.py
Результат:
    charts/*.png                          — графики
    k8s-quota-report.pdf                  — сводный отчёт
    resourcequota-recommendations.yaml    — рекомендации по ResourceQuota на все неймспейсы
"""
import datetime
import math
import os
import re

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from matplotlib import font_manager  # noqa: E402
from matplotlib.ticker import FuncFormatter  # noqa: E402

from reportlab.lib import colors  # noqa: E402
from reportlab.lib.enums import TA_CENTER, TA_LEFT  # noqa: E402
from reportlab.lib.pagesizes import A4, landscape  # noqa: E402
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet  # noqa: E402
from reportlab.lib.units import cm  # noqa: E402
from reportlab.platypus import (BaseDocTemplate, Frame, Image, KeepTogether,  # noqa: E402
                                LongTable, NextPageTemplate, PageBreak, PageTemplate,
                                Paragraph, Spacer, Table, TableStyle, XPreformatted)
from reportlab.platypus.tableofcontents import TableOfContents  # noqa: E402

# ----------------------------------------------------------------------------
# Пути и константы
# ----------------------------------------------------------------------------
BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data", "vip_pods_avg_usage.csv")
CHARTS = os.path.join(BASE, "charts")
PDF_PATH = os.path.join(BASE, "k8s-quota-report.pdf")
YAML_PATH = os.path.join(BASE, "resourcequota-recommendations.yaml")
os.makedirs(CHARTS, exist_ok=True)

REPORT_DATE = "1 декабря 2026"
PAGE_W, PAGE_H = A4
MARGIN_LR = 1.6 * cm
MARGIN_TOP = 1.9 * cm
MARGIN_BOTTOM = 1.7 * cm
CONTENT_W = PAGE_W - 2 * MARGIN_LR  # ≈ 17.8 cm

# Категории неймспейсов
INFRA_NS = {"kube-system", "kube-flannel", "longhorn-system", "ingress-nginx",
            "nfs-subdir-external-provisioner", "cms-agent"}
OBS_NS = {"monitoring", "signoz-exporter", "fluentd-system"}
BROKER_NS = {"rabbitmq"}
CAT_ORDER = ["Бизнес-приложения", "Инфраструктура", "Наблюдаемость", "Брокер"]
CAT_COLORS = {"Бизнес-приложения": "#2563eb", "Инфраструктура": "#64748b",
              "Наблюдаемость": "#8b5cf6", "Брокер": "#f59e0b"}

# Модель квот (коэффициенты)
K_REQ_CPU = 1.5      # requests.cpu на под  = max(avg_cpu * 1.5, FLOOR_REQ_CPU)
K_LIM_CPU = 3.0      # limits.cpu   на под  = max(avg_cpu * 3.0, FLOOR_LIM_CPU)
K_REQ_MEM = 1.5      # requests.memory на под = max(avg_mem * 1.5, FLOOR_REQ_MEM)
K_LIM_MEM = 2.0      # limits.memory на под = max(avg_mem * 2.0, FLOOR_LIM_MEM)
FLOOR_REQ_CPU, FLOOR_LIM_CPU = 0.1, 0.2
FLOOR_REQ_MEM, FLOOR_LIM_MEM = 64, 128   # MiB
K_NS = 1.3           # запас на уровне неймспейса (rolling update surge, HPA)
K_PODS = 1.5         # квота на количество подов

# ----------------------------------------------------------------------------
# Утилиты форматирования
# ----------------------------------------------------------------------------
def n(x, d=2):
    """Число с запятой как десятичным разделителем (русская типографика)."""
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "—"
    s = f"{x:,.{d}f}".replace(",", " ").replace(".", ",")
    return s


def fmt_cpu_cores(x):
    """0.165 -> '165m', 1.65 -> '1,65'."""
    if x < 1:
        return f"{int(round(x * 1000))}m"
    return n(x, 2)


def fmt_mem(mi):
    if mi >= 1024:
        return f"{n(mi / 1024, 1)} Gi"
    return f"{n(mi, 0)} Mi"


def yaml_cpu(x):
    if x < 1:
        return f"{int(round(x * 1000))}m"
    if abs(x - round(x)) < 1e-9:
        return str(int(round(x)))
    return f"{x:.2f}".rstrip("0").rstrip(".")


def yaml_mem(mi):
    if mi >= 1024 and mi % 1024 == 0:
        return f"{int(mi // 1024)}Gi"
    return f"{int(round(mi))}Mi"


def nice_cpu(x):
    if x <= 1:
        return math.ceil(x * 4) / 4
    if x <= 10:
        return math.ceil(x * 2) / 2
    if x <= 50:
        return float(math.ceil(x))
    return float(math.ceil(x / 5) * 5)


def nice_mem(mi):
    if mi <= 1024:
        return float(math.ceil(mi / 64) * 64)
    if mi <= 4096:
        return float(math.ceil(mi / 256) * 256)
    if mi <= 16384:
        return float(math.ceil(mi / 512) * 512)
    return float(math.ceil(mi / 1024) * 1024)


def esc(s):
    """Экранирование для Paragraph/XPreformatted (reportlab-разметка)."""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


RS_RE = re.compile(r"^(.*)-[a-z0-9]{8,10}-[a-z0-9]{5}$")
STS_RE = re.compile(r"^(.*)-(\d+)$")
DS_RE = re.compile(r"^(.*)-[a-z0-9]{5}$")


def workload_of(pod):
    for rx in (RS_RE, STS_RE, DS_RE):
        m = rx.match(pod)
        if m:
            return m.group(1)
    return pod


def category_of(ns):
    if ns in INFRA_NS:
        return "Инфраструктура"
    if ns in OBS_NS:
        return "Наблюдаемость"
    if ns in BROKER_NS:
        return "Брокер"
    return "Бизнес-приложения"


# ----------------------------------------------------------------------------
# Загрузка и обогащение данных
# ----------------------------------------------------------------------------
df = pd.read_csv(DATA, header=None, names=["ns", "pod", "cpu", "mem"])
df["workload"] = df["pod"].map(workload_of)
df["category"] = df["ns"].map(category_of)
# Расчётные значения на под (по модели квот)
df["req_cpu"] = np.maximum(df["cpu"] * K_REQ_CPU, FLOOR_REQ_CPU)
df["lim_cpu"] = np.maximum(df["cpu"] * K_LIM_CPU, FLOOR_LIM_CPU)
df["req_mem"] = np.maximum(df["mem"] * K_REQ_MEM, FLOOR_REQ_MEM)
df["lim_mem"] = np.maximum(df["mem"] * K_LIM_MEM, FLOOR_LIM_MEM)

TOTAL_PODS = len(df)
TOTAL_NS = df["ns"].nunique()
TOTAL_CPU = df["cpu"].sum()
TOTAL_MEM = df["mem"].sum()
MED_CPU, MED_MEM = df["cpu"].median(), df["mem"].median()
IDLE_PODS = int((df["cpu"] < 0.005).sum())

# Перцентили для LimitRange по умолчанию: request = p75, limit = p95 (по всему кластеру)
P75_CPU, P75_MEM = df["cpu"].quantile(0.75), df["mem"].quantile(0.75)
P95_CPU, P95_MEM = df["cpu"].quantile(0.95), df["mem"].quantile(0.95)
LR_REQ_CPU = math.ceil(P75_CPU * 1000 / 50) * 50 / 1000          # округление вверх до 50m
LR_REQ_MEM = math.ceil(P75_MEM / 32) * 32                          # до 32 Mi
LR_LIM_CPU = math.ceil(P95_CPU * 1000 / 100) * 100 / 1000          # до 100m
LR_LIM_MEM = math.ceil(P95_MEM / 128) * 128                        # до 128 Mi

# Сводка по неймспейсам
ns = (df.groupby("ns")
        .agg(pods=("pod", "count"), cpu_sum=("cpu", "sum"), cpu_med=("cpu", "median"),
             cpu_max=("cpu", "max"), mem_sum=("mem", "sum"), mem_med=("mem", "median"),
             mem_max=("mem", "max"), req_cpu_pod=("req_cpu", "sum"), lim_cpu_pod=("lim_cpu", "sum"),
             req_mem_pod=("req_mem", "sum"), lim_mem_pod=("lim_mem", "sum"))
        .reset_index())
ns["category"] = ns["ns"].map(category_of)
ns["q_req_cpu"] = (ns["req_cpu_pod"] * K_NS).map(nice_cpu)
ns["q_lim_cpu"] = (ns["lim_cpu_pod"] * K_NS).map(nice_cpu)
ns["q_req_mem"] = (ns["req_mem_pod"] * K_NS).map(nice_mem)
ns["q_lim_mem"] = (ns["lim_mem_pod"] * K_NS).map(nice_mem)
ns["q_pods"] = np.maximum(np.ceil(ns["pods"] * K_PODS), ns["pods"] + 1).astype(int)
ns = ns.sort_values("cpu_sum", ascending=False).reset_index(drop=True)

SUM_Q_REQ_CPU = ns["q_req_cpu"].sum()
SUM_Q_LIM_CPU = ns["q_lim_cpu"].sum()
SUM_Q_REQ_MEM = ns["q_req_mem"].sum()
SUM_Q_LIM_MEM = ns["q_lim_mem"].sum()

# Сводка по workload'ам (Deployment/StatefulSet/DaemonSet)
wl = (df.groupby(["ns", "workload"])
        .agg(replicas=("pod", "count"), cpu_sum=("cpu", "sum"), cpu_mean=("cpu", "mean"),
             mem_sum=("mem", "sum"), mem_mean=("mem", "mean"))
        .reset_index().sort_values("cpu_sum", ascending=False).reset_index(drop=True))

cat = df.groupby("category").agg(pods=("pod", "count"), cpu=("cpu", "sum"), mem=("mem", "sum"))
cat = cat.reindex(CAT_ORDER).fillna(0)

# Концентрация (Парето)
def concentration(series, share):
    s = series.sort_values(ascending=False)
    cum = s.cumsum() / s.sum()
    return int((cum < share).sum() + 1)

CPU_50, CPU_80, CPU_90 = (concentration(df["cpu"], x) for x in (0.5, 0.8, 0.9))
MEM_50, MEM_80, MEM_90 = (concentration(df["mem"], x) for x in (0.5, 0.8, 0.9))
NS_CPU_50, NS_CPU_80 = concentration(ns.set_index("ns")["cpu_sum"], 0.5), concentration(ns.set_index("ns")["cpu_sum"], 0.8)
NS_MEM_50, NS_MEM_80 = concentration(ns.set_index("ns")["mem_sum"], 0.5), concentration(ns.set_index("ns")["mem_sum"], 0.8)

top3_ns = ns.head(3)
TOP3_CPU_SHARE = top3_ns["cpu_sum"].sum() / TOTAL_CPU

# Ключевые «портреты»
kyc = df[df["ns"] == "kyc-kamkombank"]
kyc_workers = kyc[kyc["workload"].str.startswith("kyc-queue-queue-")]
kyc_default = kyc[kyc["workload"] == "kyc-queue-queue-default"]

obs_cpu = cat.loc["Наблюдаемость", "cpu"]
obs_mem = cat.loc["Наблюдаемость", "mem"]
signoz = ns[ns["ns"] == "signoz-exporter"].iloc[0]

big_heap = df[(df["mem"] >= 1000) & (df["cpu"] < 0.1)].sort_values("mem", ascending=False)

idle = df[df["cpu"] < 0.005]
aeb_dash = ns[ns["ns"] == "consumer-aeb-dashboard"].iloc[0]

# ----------------------------------------------------------------------------
# Графика
# ----------------------------------------------------------------------------
plt.rcParams.update({
    "font.family": "DejaVu Sans",
    "font.size": 8.5,
    "axes.titlesize": 10,
    "axes.titleweight": "bold",
    "axes.titlelocation": "left",
    "axes.labelsize": 8.5,
    "axes.spines.top": False,
    "axes.spines.right": False,
    "axes.edgecolor": "#cbd5e1",
    "axes.labelcolor": "#334155",
    "xtick.color": "#475569",
    "ytick.color": "#475569",
    "grid.color": "#e5e7eb",
    "grid.linewidth": 0.6,
    "axes.axisbelow": True,
    "figure.dpi": 200,
    "savefig.dpi": 200,
})
PRIMARY, ACCENT, GREEN, RED, PURPLE, GRAY, DARK = ("#2563eb", "#f59e0b", "#10b981", "#ef4444", "#8b5cf6", "#94a3b8", "#0f172a")


def save(fig, name):
    path = os.path.join(CHARTS, name)
    fig.savefig(path, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return path


def hbar(ax, labels, values, color, fmt, title, xlabel):
    y = np.arange(len(labels))
    bars = ax.barh(y, values, color=color, height=0.68)
    ax.set_yticks(y)
    ax.set_yticklabels(labels, fontsize=7.8)
    ax.invert_yaxis()
    ax.set_title(title, loc="left")
    ax.set_xlabel(xlabel)
    ax.grid(axis="y", visible=False)
    ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: fmt(v)))
    for b, v in zip(bars, values):
        ax.text(b.get_width() * 1.01, b.get_y() + b.get_height() / 2, fmt(v), va="center", fontsize=7.2, color="#334155")
    ax.set_xlim(0, max(values) * 1.16)
    return bars


# --- Рис. 1. Топ-15 неймспейсов по CPU и памяти ---
top15 = ns.head(15)
fig, axes = plt.subplots(2, 1, figsize=(7.0, 6.6))
colors_list = [CAT_COLORS[c] for c in top15["category"]]
hbar(axes[0], top15["ns"], top15["cpu_sum"], PRIMARY, lambda v: n(v, 1), "Топ-15 неймспейсов по среднему потреблению CPU, ядер", "vCPU (среднее за период)")
for b, c in zip(axes[0].patches, colors_list):
    b.set_color(c)
top15m = ns.sort_values("mem_sum", ascending=False).head(15)
hbar(axes[1], top15m["ns"], top15m["mem_sum"] / 1024, ACCENT, lambda v: n(v, 1) + " Gi", "Топ-15 неймспейсов по среднему потреблению памяти, GiB", "GiB (working set, среднее за период)")
for b, c in zip(axes[1].patches, [CAT_COLORS[c_] for c_ in top15m["category"]]):
    b.set_color(c)
handles = [plt.Rectangle((0, 0), 1, 1, color=CAT_COLORS[c]) for c in CAT_ORDER]
fig.legend(handles, CAT_ORDER, loc="lower center", ncol=4, frameon=False, fontsize=7.5, bbox_to_anchor=(0.5, -0.01))
fig.tight_layout(rect=(0, 0.03, 1, 1))
FIG_TOP_NS = save(fig, "fig_top_ns.png")

# --- Рис. 2. Парето: концентрация потребления по подам ---
fig, axes = plt.subplots(1, 2, figsize=(7.0, 2.9))
for ax, col, share_pts, color, label in ((axes[0], "cpu", (CPU_50, CPU_80, CPU_90), PRIMARY, "CPU"),
                                          (axes[1], "mem", (MEM_50, MEM_80, MEM_90), ACCENT, "памяти")):
    s = df[col].sort_values(ascending=False).values
    cum = np.cumsum(s) / s.sum() * 100
    x = np.arange(1, len(s) + 1)
    ax.fill_between(x, cum, color=color, alpha=0.12)
    ax.plot(x, cum, color=color, lw=1.6)
    for thr, cnt in zip((50, 80, 90), share_pts):
        ax.axvline(cnt, color=GRAY, lw=0.8, ls="--")
        ax.scatter([cnt], [thr], color=color, zorder=3, s=18)
    txt = "\n".join(f"{thr}% {label} → {cnt} подов ({cnt / len(s) * 100:.0f}%)" for thr, cnt in zip((50, 80, 90), share_pts))
    ax.text(0.97, 0.06, txt, transform=ax.transAxes, ha="right", va="bottom", fontsize=7, color="#334155",
            bbox=dict(boxstyle="round,pad=0.4", fc="white", ec="#e5e7eb", lw=0.6))
    ax.set_xlim(0, len(s))
    ax.set_ylim(0, 103)
    ax.set_title(f"Доля суммарного {label if col == 'mem' else 'CPU'} нарастающим итогом", loc="left")
    ax.set_xlabel("поды, ранжированные по потреблению (слева — самые прожорливые)")
    ax.set_ylabel("накопленная доля, %")
fig.tight_layout()
FIG_PARETO = save(fig, "fig_pareto.png")

# --- Рис. 3. Распределение подов по потреблению ---
cpu_edges = [0, 0.005, 0.05, 0.1, 0.25, 0.5, 1, 2, 5]
cpu_labels = ["≈0\n(<5m)", "5–50m", "50–\n100m", "100–\n250m", "250–\n500m", "0.5–1", "1–2", ">2"]
mem_edges = [0, 32, 64, 128, 256, 512, 1024, 2048, 20000]
mem_labels = ["<32", "32–64", "64–128", "128–256", "256–512", "512–1024", "1–2\nGi", ">2\nGi"]
cpu_counts = pd.cut(df["cpu"], cpu_edges, labels=cpu_labels, include_lowest=True).value_counts().reindex(cpu_labels)
mem_counts = pd.cut(df["mem"], mem_edges, labels=mem_labels, include_lowest=True).value_counts().reindex(mem_labels)

fig, axes = plt.subplots(1, 2, figsize=(7.0, 2.9))
for ax, counts, color, title, unit in ((axes[0], cpu_counts, PRIMARY, "Распределение подов по среднему CPU", "vCPU"),
                                        (axes[1], mem_counts, ACCENT, "Распределение подов по средней памяти, MiB", "MiB")):
    bars = ax.bar(range(len(counts)), counts.values, color=color, width=0.72)
    ax.set_xticks(range(len(counts)))
    ax.set_xticklabels([str(c).replace("\n", " ") for c in counts.index], fontsize=6.9, rotation=30, ha="right", rotation_mode="anchor")
    ax.set_title(title, loc="left")
    ax.grid(axis="x", visible=False)
    ax.set_ylabel("подов")
    for b, v in zip(bars, counts.values):
        ax.text(b.get_x() + b.get_width() / 2, v + 5, f"{v}\n{v / TOTAL_PODS * 100:.0f}%", ha="center", va="bottom", fontsize=6.8, color="#334155")
    ax.set_ylim(0, max(counts.values) * 1.28)
fig.tight_layout()
FIG_HIST = save(fig, "fig_hist.png")

# --- Рис. 4. Scatter CPU vs RAM ---
fig, ax = plt.subplots(figsize=(7.0, 3.9))
x = df["cpu"].clip(lower=0.003)
y = df["mem"]
for c in CAT_ORDER:
    m = df["category"] == c
    ax.scatter(x[m], y[m], s=16, alpha=0.75, color=CAT_COLORS[c], label=f"{c} ({m.sum()})", edgecolors="none")
ax.set_xscale("log")
ax.set_yscale("log")
ax.set_ylim(1.5, 40000)
ax.set_xlabel("среднее потребление CPU, ядер (log; 0 показан как 3m)")
ax.set_ylabel("средняя память, MiB (log)")
ax.set_title("Профиль нагрузки каждого пода: CPU × память", loc="left")
ax.axvline(MED_CPU, color=GRAY, lw=0.8, ls="--")
ax.axhline(MED_MEM, color=GRAY, lw=0.8, ls="--")
ax.text(MED_CPU * 1.15, 2.0, f"медиана CPU = {fmt_cpu_cores(MED_CPU)}", fontsize=7, color="#475569")
ax.text(0.0033, MED_MEM * 1.15, f"медиана памяти = {fmt_mem(MED_MEM)}", fontsize=7, color="#475569")
ann = [
    ("prometheus-deployment", "monitoring", "Prometheus", (-8, 10), "right"),
    ("core-kamkombank-core", "core-kamkombank", "core-kamkombank-core-0 · 11,1 Gi", (-10, -4), "right"),
    ("core-report-vip-core", "core-report-vip", "core-report-vip-core-0 · 6,1 Gi", (-10, 2), "right"),
    ("pf-queue-queue-default", "pf-vip", "pf-queue-queue-default", (-10, -4), "right"),
    ("kyc-queue-queue-default", "kyc-kamkombank", "kyc-queue-queue-default ×30", (-10, -20), "right"),
    ("k8s-infra-otel-agent", "signoz-exporter", "signoz-exporter (otel-agent)", (-10, 9), "right"),
]
for wname, nsname, label, off, ha in ann:
    sub = df[(df["ns"] == nsname) & (df["workload"].str.contains(wname, regex=False))]
    if sub.empty:
        continue
    r = sub.sort_values("mem", ascending=False).iloc[0]
    ax.annotate(label, (max(r["cpu"], 0.003), r["mem"]), xytext=off, textcoords="offset points", fontsize=6.6, ha=ha,
                color="#0f172a", arrowprops=dict(arrowstyle="-", color="#94a3b8", lw=0.6))
ax.legend(frameon=False, fontsize=7, loc="lower right")
fig.tight_layout()
FIG_SCATTER = save(fig, "fig_scatter.png")

# --- Рис. 5. Топ-12 workload'ов по CPU ---
top_wl = wl.head(12)
fig, ax = plt.subplots(figsize=(7.0, 3.8))
labels = [f"{r.workload}  ·  {r.ns}" for r in top_wl.itertuples()]
vals = top_wl["cpu_sum"].values
bars = hbar(ax, labels, vals, PURPLE, lambda v: n(v, 1), "Топ-12 workload'ов (Deployment/StatefulSet) по суммарному CPU", "vCPU суммарно на все реплики (среднее)")
for b, r in zip(bars, top_wl.itertuples()):
    b.set_color(PURPLE if r.replicas < 10 else RED)
    ax.text(b.get_width() * 1.01 + (max(vals) * 0.07), b.get_y() + b.get_height() / 2,
            f"{r.replicas} × {fmt_cpu_cores(r.cpu_mean)}", va="center", fontsize=6.8, color="#64748b")
ax.set_xlim(0, max(vals) * 1.38)
fig.tight_layout()
FIG_WL = save(fig, "fig_workloads.png")

# --- Рис. 6. Фактическое потребление vs рекомендованные квоты (топ-12 по requests.cpu) ---
qt = ns[~ns["ns"].isin(INFRA_NS)].sort_values("q_req_cpu", ascending=False).head(12).iloc[::-1]
yy = np.arange(len(qt))
h = 0.26
quota_figs = []
for obs, req, lim, title, xlabel, fname in (
    (qt["cpu_sum"], qt["q_req_cpu"], qt["q_lim_cpu"], "CPU: среднее потребление и рекомендованные квоты, vCPU", "vCPU", "fig_quota_cpu.png"),
    (qt["mem_sum"] / 1024, qt["q_req_mem"] / 1024, qt["q_lim_mem"] / 1024, "Память: среднее потребление и рекомендованные квоты, GiB", "GiB", "fig_quota_mem.png"),
):
    fig, ax = plt.subplots(figsize=(7.0, 3.1))
    ax.barh(yy + h, obs, height=h, color=GRAY, label="факт (среднее за период)")
    ax.barh(yy, req, height=h, color=PRIMARY, label="requests.* — рекомендованная квота")
    ax.barh(yy - h, lim, height=h, color=ACCENT, label="limits.* — рекомендованная квота")
    ax.set_yticks(yy)
    ax.set_yticklabels(qt["ns"], fontsize=7.5)
    ax.set_title(title, loc="left")
    ax.set_xlabel(xlabel)
    ax.grid(axis="y", visible=False)
    mx = float(max(lim.max(), req.max(), obs.max()))
    for bars in ax.patches:
        w = bars.get_width()
        if w >= mx * 0.05:
            ax.text(w + mx * 0.01, bars.get_y() + bars.get_height() / 2, n(w, 1), va="center", fontsize=6.5, color="#334155")
    ax.set_xlim(0, mx * 1.15)
    ax.legend(frameon=False, fontsize=7, loc="lower right")
    fig.tight_layout()
    quota_figs.append(save(fig, fname))
FIG_QUOTA_CPU, FIG_QUOTA_MEM = quota_figs

# --- Рис. 7. Доли категорий неймспейсов ---
fig, axes = plt.subplots(1, 2, figsize=(7.0, 2.6))
for ax, col, title in ((axes[0], "cpu", "Доля CPU по категориям неймспейсов"), (axes[1], "mem", "Доля памяти по категориям неймспейсов")):
    vals = cat[col].values
    wedges, _ = ax.pie(vals, colors=[CAT_COLORS[c] for c in CAT_ORDER], startangle=90, counterclock=False,
                       wedgeprops=dict(width=0.38, edgecolor="white"))
    total = vals.sum()
    ax.set_title(title, loc="left")
    for w, c, v in zip(wedges, CAT_ORDER, vals):
        if v / total >= 0.04:
            ang = math.radians((w.theta2 + w.theta1) / 2)
            ax.text(0.78 * math.cos(ang), 0.78 * math.sin(ang), f"{v / total * 100:.0f}%", ha="center", va="center", fontsize=7.5, color="white", fontweight="bold")
    ax.text(0, 0, f"{n(total / 1024 if col == 'mem' else total, 0)}\n{'GiB' if col == 'mem' else 'vCPU'}", ha="center", va="center", fontsize=8.5, color="#0f172a")
fig.legend(handles=[plt.Rectangle((0, 0), 1, 1, color=CAT_COLORS[c]) for c in CAT_ORDER],
           labels=[f"{c} — {int(cat.loc[c, 'pods'])} подов" for c in CAT_ORDER], loc="lower center", ncol=4, frameon=False, fontsize=7.2, bbox_to_anchor=(0.5, -0.04))
fig.tight_layout(rect=(0, 0.06, 1, 1))
FIG_CAT = save(fig, "fig_categories.png")

# --- Рис. 8. CPU на под по топ-12 неймспейсам (strip) ---
strip_ns = ns.head(12)["ns"].tolist()
fig, ax = plt.subplots(figsize=(7.0, 3.3))
rng = np.random.default_rng(7)
for i, name in enumerate(strip_ns):
    vals = df[df["ns"] == name]["cpu"].clip(lower=0.003).values
    jitter = rng.uniform(-0.28, 0.28, size=len(vals))
    ax.scatter(vals, i + jitter, s=14, alpha=0.7, color=PRIMARY, edgecolors="none")
    med = np.median(vals)
    ax.plot([med, med], [i - 0.38, i + 0.38], color=DARK, lw=1.6)
    ax.text(0.00125, i, f"n={len(vals)}", fontsize=6.5, color="#64748b", ha="left", va="center")
ax.set_yticks(range(len(strip_ns)))
ax.set_yticklabels(strip_ns, fontsize=7.5)
ax.invert_yaxis()
ax.set_xscale("log")
ax.set_xlim(0.0011, 6)
ax.set_xlabel("средний CPU на под, ядер (log; 0 показан как 3m).  Чёрная риска — медиана по неймспейсу")
ax.set_title("Распределение CPU на под внутри топ-12 неймспейсов", loc="left")
ax.grid(axis="y", visible=False)
fig.tight_layout()
FIG_STRIP = save(fig, "fig_strip.png")

# ----------------------------------------------------------------------------
# YAML с рекомендованными квотами
# ----------------------------------------------------------------------------
def quota_doc(row):
    name = row["ns"]
    return (
        f"apiVersion: v1\n"
        f"kind: ResourceQuota\n"
        f"metadata:\n"
        f"  name: {name}-quota\n"
        f"  namespace: {name}\n"
        f"spec:\n"
        f"  hard:\n"
        f"    pods: \"{int(row['q_pods'])}\"\n"
        f"    requests.cpu: {yaml_cpu(row['q_req_cpu'])}\n"
        f"    limits.cpu: {yaml_cpu(row['q_lim_cpu'])}\n"
        f"    requests.memory: {yaml_mem(row['q_req_mem'])}\n"
        f"    limits.memory: {yaml_mem(row['q_lim_mem'])}\n"
    )


yaml_parts = [
    "# ResourceQuota: рекомендации на основе средних значений Prometheus (vip_pods_avg_usage.csv)\n"
    f"# Сгенерировано {REPORT_DATE}. Модель расчёта описана в k8s-quota-report.pdf, раздел 6.\n"
    "#\n"
    f"#   requests.cpu    на под = max(avg_cpu × {K_REQ_CPU}, {int(FLOOR_REQ_CPU*1000)}m);   limits.cpu    = max(avg_cpu × {K_LIM_CPU}, {int(FLOOR_LIM_CPU*1000)}m)\n"
    f"#   requests.memory на под = max(avg_mem × {K_REQ_MEM}, {FLOOR_REQ_MEM}Mi);  limits.memory = max(avg_mem × {K_LIM_MEM}, {FLOOR_LIM_MEM}Mi)\n"
    f"#   квота неймспейса = Σ по подам × {K_NS} (запас на surge/HPA), округление вверх до «круглых» значений\n"
    f"#   pods = ceil(pods × {K_PODS})\n"
    "#\n"
    "# Порядок применения: сначала выставить requests/limits в подах (иначе квота на requests не будет\n"
    "# считаться заполненной), затем применить квоту. Для инфраструктурных неймспейсов — только после\n"
    "# согласования с командой платформы (см. блок в конце файла).\n",
]
for cat_name in ("Бизнес-приложения", "Наблюдаемость", "Брокер", "Инфраструктура"):
    part = ns[ns["category"] == cat_name].sort_values("ns")
    yaml_parts.append(f"\n# ======== {cat_name} ({len(part)}) ========\n")
    for row in part.itertuples():
        yaml_parts.append("---\n" + quota_doc(row._asdict()))
with open(YAML_PATH, "w", encoding="utf-8") as fh:
    fh.write("".join(yaml_parts))

# ----------------------------------------------------------------------------
# PDF
# ----------------------------------------------------------------------------
FONT_DIR = os.path.dirname(font_manager.findfont("DejaVu Sans"))
from reportlab.pdfbase import pdfmetrics  # noqa: E402
from reportlab.pdfbase.ttfonts import TTFont  # noqa: E402

pdfmetrics.registerFont(TTFont("DejaVu", os.path.join(FONT_DIR, "DejaVuSans.ttf")))
pdfmetrics.registerFont(TTFont("DejaVu-Bold", os.path.join(FONT_DIR, "DejaVuSans-Bold.ttf")))
pdfmetrics.registerFont(TTFont("DejaVu-Italic", os.path.join(FONT_DIR, "DejaVuSans-Oblique.ttf")))
pdfmetrics.registerFont(TTFont("DejaVu-BoldItalic", os.path.join(FONT_DIR, "DejaVuSans-BoldOblique.ttf")))
pdfmetrics.registerFont(TTFont("DejaVuMono", os.path.join(FONT_DIR, "DejaVuSansMono.ttf")))
pdfmetrics.registerFont(TTFont("DejaVuMono-Bold", os.path.join(FONT_DIR, "DejaVuSansMono-Bold.ttf")))
from reportlab.pdfbase.pdfmetrics import registerFontFamily  # noqa: E402
registerFontFamily("DejaVu", normal="DejaVu", bold="DejaVu-Bold", italic="DejaVu-Italic", boldItalic="DejaVu-BoldItalic")

NAVY = colors.HexColor("#0f172a")
SLATE = colors.HexColor("#475569")
MUTED = colors.HexColor("#94a3b8")
LINE = colors.HexColor("#e5e7eb")
BLUE = colors.HexColor("#2563eb")
BLUE_BG = colors.HexColor("#eff6ff")
AMBER_BG = colors.HexColor("#fffbeb")
AMBER = colors.HexColor("#d97706")
GREEN_BG = colors.HexColor("#ecfdf5")
GREEN = colors.HexColor("#059669")
RED_BG = colors.HexColor("#fef2f2")
RED = colors.HexColor("#dc2626")
ZEBRA = colors.HexColor("#f8fafc")

ss = getSampleStyleSheet()
S = {}
S["cover_label"] = ParagraphStyle("cover_label", fontName="DejaVu-Bold", fontSize=9, textColor=BLUE, spaceAfter=6, leading=12)
S["cover_title"] = ParagraphStyle("cover_title", fontName="DejaVu-Bold", fontSize=23, textColor=NAVY, leading=29, spaceAfter=8)
S["cover_sub"] = ParagraphStyle("cover_sub", fontName="DejaVu", fontSize=11, textColor=SLATE, leading=16, spaceAfter=14)
S["h1"] = ParagraphStyle("H1", fontName="DejaVu-Bold", fontSize=15, textColor=NAVY, spaceBefore=6, spaceAfter=8, leading=19, keepWithNext=1)
S["h2"] = ParagraphStyle("H2", fontName="DejaVu-Bold", fontSize=11.5, textColor=BLUE, spaceBefore=9, spaceAfter=4, leading=15, keepWithNext=1)
S["cover_h"] = ParagraphStyle("cover_h", fontName="DejaVu-Bold", fontSize=11.5, textColor=BLUE, spaceBefore=9, spaceAfter=4, leading=15, keepWithNext=1)
S["body"] = ParagraphStyle("body", fontName="DejaVu", fontSize=9.3, textColor=colors.HexColor("#1e293b"), leading=13.6, spaceAfter=5, alignment=TA_LEFT)
S["small"] = ParagraphStyle("small", fontName="DejaVu", fontSize=8, textColor=SLATE, leading=11.5, spaceAfter=3)
S["bullet"] = ParagraphStyle("bullet", parent=S["body"], leftIndent=11, bulletIndent=1, spaceAfter=3.5)
S["caption"] = ParagraphStyle("caption", fontName="DejaVu-Italic", fontSize=7.8, textColor=MUTED, leading=10.5, spaceBefore=2, spaceAfter=8, alignment=TA_CENTER)
S["th"] = ParagraphStyle("th", fontName="DejaVu-Bold", fontSize=7.0, textColor=colors.white, leading=9.0)
S["th_r"] = ParagraphStyle("th_r", parent=S["th"], alignment=2)
S["td"] = ParagraphStyle("td", fontName="DejaVu", fontSize=7.4, textColor=colors.HexColor("#1e293b"), leading=9.4)
S["td_r"] = ParagraphStyle("td_r", parent=S["td"], alignment=2)
S["td_b"] = ParagraphStyle("td_b", parent=S["td"], fontName="DejaVu-Bold")
S["td_br"] = ParagraphStyle("td_br", parent=S["td_r"], fontName="DejaVu-Bold")
S["code"] = ParagraphStyle("code", fontName="DejaVuMono", fontSize=6.9, textColor=colors.HexColor("#1e293b"), leading=9.6, backColor=colors.HexColor("#f1f5f9"),
                           borderPadding=(5, 6, 5, 6), spaceBefore=3, spaceAfter=8)
S["callout"] = ParagraphStyle("callout", fontName="DejaVu", fontSize=9.2, textColor=colors.HexColor("#1e293b"), leading=13.2)
S["kpi"] = ParagraphStyle("kpi", fontName="DejaVu", fontSize=8.2, textColor=SLATE, leading=11.5, alignment=TA_CENTER)
S["toc_h"] = ParagraphStyle("toch", fontName="DejaVu-Bold", fontSize=13, textColor=NAVY, spaceAfter=8)
S["toc0"] = ParagraphStyle("toc0", fontName="DejaVu-Bold", fontSize=9.5, textColor=NAVY, leftIndent=0, leading=15)
S["toc1"] = ParagraphStyle("toc1", fontName="DejaVu", fontSize=8.8, textColor=SLATE, leftIndent=14, leading=13)


def P(text, style="body"):
    return Paragraph(text, S[style])


def bullets(items, style="bullet"):
    return [Paragraph(t, S[style], bulletText="•") for t in items]


def heading(text, level=1):
    return Paragraph(text, S["h1" if level == 1 else "h2"])


def callout(paragraphs, bg=BLUE_BG, bar=BLUE):
    inner = Table([[paragraphs]], colWidths=[CONTENT_W - 6])
    inner.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 8), ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                               ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                               ("BACKGROUND", (0, 0), (-1, -1), bg), ("LINEBEFORE", (0, 0), (-1, -1), 3, bar)]))
    return KeepTogether([inner, Spacer(1, 7)])


def code_block(text):
    return KeepTogether(XPreformatted(esc(text), S["code"]))


def img(path, width=CONTENT_W):
    from PIL import Image as PILImage
    with PILImage.open(path) as im:
        w, h = im.size
    return Image(path, width=width, height=width * h / w)


def table(rows, col_widths, align_right_from=1, header_bg=NAVY, font_small=False, zebra=True, repeat=1):
    """rows[0] — заголовок (строки), остальные — данные (строки/числа)."""
    data = []
    for i, r in enumerate(rows):
        cells = []
        for j, v in enumerate(r):
            right = j >= align_right_from
            if i == 0:
                st = S["th_r"] if right else S["th"]
            else:
                st = S["td_r"] if right else S["td"]
            cells.append(Paragraph(str(v), st))
        data.append(cells)
    t = LongTable(data, colWidths=col_widths, repeatRows=repeat)
    style = [("BACKGROUND", (0, 0), (-1, 0), header_bg), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
             ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
             ("TOPPADDING", (0, 0), (-1, -1), 2.6), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.6),
             ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4),
             ("LINEBELOW", (0, 0), (-1, 0), 0.6, NAVY),
             ("LINEBELOW", (0, 1), (-1, -1), 0.3, LINE)]
    if zebra:
        for i in range(1, len(data)):
            if i % 2 == 0:
                style.append(("BACKGROUND", (0, i), (-1, i), ZEBRA))
    t.setStyle(TableStyle(style))
    return t


LAND_W, LAND_H = landscape(A4)
CONTENT_W_LAND = LAND_W - 2 * MARGIN_LR


class ReportDoc(BaseDocTemplate):
    def __init__(self, filename, **kw):
        BaseDocTemplate.__init__(self, filename, **kw)
        frame = Frame(MARGIN_LR, MARGIN_BOTTOM, CONTENT_W, PAGE_H - MARGIN_TOP - MARGIN_BOTTOM, id="main",
                      leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
        frame_l = Frame(MARGIN_LR, MARGIN_BOTTOM, CONTENT_W_LAND, LAND_H - MARGIN_TOP - MARGIN_BOTTOM, id="land",
                        leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
        self.addPageTemplates([PageTemplate(id="main", frames=[frame], onPage=decorate_page),
                               PageTemplate(id="landscape", frames=[frame_l], pagesize=landscape(A4), onPage=decorate_page)])

    def afterFlowable(self, flowable):
        if isinstance(flowable, Paragraph) and flowable.style.name in ("H1", "H2"):
            level = 0 if flowable.style.name == "H1" else 1
            text = flowable.getPlainText()
            key = f"h{level}-{self.seq.nextf('toc')}"
            self.canv.bookmarkPage(key)
            self.canv.addOutlineEntry(text, key, level=level, closed=False)
            self.notify("TOCEntry", (level, text, self.page, key))


def decorate_page(canvas, doc):
    canvas.saveState()
    pw, ph = canvas._pagesize
    if doc.page > 1:
        canvas.setFont("DejaVu", 7.3)
        canvas.setFillColor(MUTED)
        canvas.drawString(MARGIN_LR, ph - 1.05 * cm, "Сводный отчёт · потребление ресурсов и ResourceQuota в Kubernetes")
        canvas.drawRightString(pw - MARGIN_LR, ph - 1.05 * cm, REPORT_DATE)
        canvas.setStrokeColor(LINE)
        canvas.setLineWidth(0.5)
        canvas.line(MARGIN_LR, ph - 1.3 * cm, pw - MARGIN_LR, ph - 1.3 * cm)
        canvas.line(MARGIN_LR, 1.3 * cm, pw - MARGIN_LR, 1.3 * cm)
        canvas.drawString(MARGIN_LR, 0.85 * cm, "Источник: Prometheus (container_cpu_usage_seconds_total, container_memory_working_set_bytes) · vip_pods_avg_usage.csv")
        canvas.drawRightString(pw - MARGIN_LR, 0.85 * cm, f"стр. {doc.page}")
    canvas.restoreState()


story = []

# ===================== Обложка =====================
story.append(Spacer(1, 1.2 * cm))
story.append(P("KUBERNETES · RESOURCEQUOTA · PROMETHEUS", "cover_label"))
story.append(P("Сводный отчёт по потреблению ресурсов и квотам", "cover_title"))
story.append(P(f"Анализ средних значений CPU и памяти по {TOTAL_PODS} подам в {TOTAL_NS} неймспейсах кластера "
               f"и расчёт рекомендованных ResourceQuota для каждого неймспейса", "cover_sub"))
story.append(P(REPORT_DATE, "small"))
story.append(Spacer(1, 0.5 * cm))

kpi = [
    (f"<font size='21' color='#2563eb'><b>{n(TOTAL_CPU, 1)}</b></font> <font size='9' color='#475569'>vCPU</font><br/>суммарное среднее потребление CPU", BLUE_BG),
    (f"<font size='21' color='#d97706'><b>{n(TOTAL_MEM / 1024, 1)}</b></font> <font size='9' color='#475569'>GiB</font><br/>суммарная средняя память (working set)", AMBER_BG),
    (f"<font size='21' color='#0f172a'><b>{TOTAL_PODS}</b></font> <font size='9' color='#475569'>/ {TOTAL_NS}</font><br/>подов / неймспейсов", ZEBRA),
    (f"<font size='21' color='#059669'><b>{n(SUM_Q_REQ_CPU, 0)}</b></font> <font size='9' color='#475569'>vCPU</font><br/>суммарная квота requests.cpu (рекомендация)", GREEN_BG),
]
kpi_table = Table([[Paragraph(t, S["kpi"]) for t, _ in kpi]], colWidths=[CONTENT_W / 4] * 4)
kpi_table.setStyle(TableStyle([("BACKGROUND", (i, 0), (i, 0), bg) for i, (_, bg) in enumerate(kpi)] +
                              [("BOX", (0, 0), (-1, -1), 0.5, LINE), ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.white),
                               ("TOPPADDING", (0, 0), (-1, -1), 10), ("BOTTOMPADDING", (0, 0), (-1, -1), 10)]))
story.append(kpi_table)
story.append(Spacer(1, 0.9 * cm))

meta_rows = [
    ["Параметр", "Значение"],
    ["Исходные данные", f"vip_pods_avg_usage.csv — {TOTAL_PODS} строк без заголовка: namespace, pod, средний CPU (ядра), средняя память (MiB)"],
    ["Источник метрик", "Prometheus (cAdvisor/kubelet): container_cpu_usage_seconds_total, container_memory_working_set_bytes"],
    ["Период усреднения", "в выгрузке не указан; значения — средние за период наблюдения Prometheus (округлены до 2 знаков)"],
    ["Что анализируется", "суммарное и удельное потребление по неймспейсам, workload'ам и подам; концентрация; профили нагрузки"],
    ["Что рассчитывается", "рекомендуемые ResourceQuota (pods, requests.cpu, limits.cpu, requests.memory, limits.memory) на каждый неймспейс"],
    ["Сопутствующие файлы", "resourcequota-recommendations.yaml — готовые манифесты квот; charts/ — графики; build_report.py — генератор отчёта"],
]
mt = Table([[Paragraph(str(c), S["th"] if i == 0 else S["td"]) for c in r] for i, r in enumerate(meta_rows)],
           colWidths=[3.6 * cm, CONTENT_W - 3.6 * cm])
mt.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), NAVY), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("TOPPADDING", (0, 0), (-1, -1), 3.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
                        ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                        ("LINEBELOW", (0, 0), (-1, -1), 0.3, LINE)]))
story.append(mt)
story.append(Spacer(1, 0.7 * cm))
story.append(P("Самые потребляющие неймспейсы", "cover_h"))
cover_rows = [["Неймспейс", "Подов", "CPU, vCPU", "доля CPU", "RAM", "доля RAM", "Квота req. cpu"]]
for r in ns.head(5).itertuples():
    cover_rows.append([r.ns, str(int(r.pods)), n(r.cpu_sum, 1), f"{r.cpu_sum / TOTAL_CPU * 100:.0f} %", fmt_mem(r.mem_sum), f"{r.mem_sum / TOTAL_MEM * 100:.0f} %", yaml_cpu(r.q_req_cpu)])
story.append(table(cover_rows, [4.6 * cm, 1.6 * cm, 2.2 * cm, 2.0 * cm, 2.2 * cm, 2.0 * cm, 3.2 * cm], align_right_from=1))

story.append(PageBreak())

# ===================== Содержание =====================
story.append(P("Содержание", "toc_h"))
toc = TableOfContents()
toc.levelStyles = [S["toc0"], S["toc1"]]
toc.dotsMinLevel = 0
story.append(toc)
story.append(PageBreak())

# ===================== 1. Ключевые выводы =====================
story.append(heading("1. Ключевые выводы"))
story.append(P(f"В кластере {TOTAL_NS} неймспейсов и {TOTAL_PODS} подов. В среднем за период наблюдения они потребляют "
               f"<b>{n(TOTAL_CPU, 1)} vCPU</b> и <b>{n(TOTAL_MEM / 1024, 1)} GiB</b> памяти (working set). "
               f"Медианный под почти ничего не ест — {fmt_cpu_cores(MED_CPU)} CPU и {fmt_mem(MED_MEM)}; "
               f"ресурсы распределены крайне неравномерно, поэтому квоты имеет смысл считать по неймспейсам, а не «средним по кластеру»."))

story.append(callout([Paragraph(f"<b>1. CPU сконцентрирован в нескольких местах.</b> {CPU_50} подов ({CPU_50 / TOTAL_PODS * 100:.1f} %) дают половину всего CPU, "
                               f"{CPU_80} подов — 80 %. Три неймспейса — <b>kyc-kamkombank</b> ({n(ns.iloc[0]['cpu_sum'], 1)} vCPU), "
                               f"<b>pf-vip</b> ({n(ns[ns.ns == 'pf-vip'].iloc[0]['cpu_sum'], 1)} vCPU) и <b>signoz-exporter</b> ({n(signoz['cpu_sum'], 1)} vCPU) — "
                               f"суммарно {n(top3_ns['cpu_sum'].sum(), 1)} vCPU, или {TOP3_CPU_SHARE * 100:.0f} % CPU кластера.", S["callout"])]))
story.append(callout([Paragraph(f"<b>2. kyc-kamkombank: {len(kyc_workers)} воркеров очереди постоянно нагружают CPU.</b> Каждый из них в среднем потребляет "
                               f"{fmt_cpu_cores(kyc_workers['cpu'].median())} CPU (воркеры queue-default — {fmt_cpu_cores(kyc_default['cpu'].mean())}), "
                               f"в сумме {n(kyc['cpu'].sum(), 1)} vCPU — {kyc['cpu'].sum() / TOTAL_CPU * 100:.0f} % кластера — при памяти всего {fmt_mem(kyc['mem'].sum())}. "
                               f"Столь ровная и постоянная нагрузка на consumer'ов очереди нетипична: нужно проверить троттлинг (CFS throttling), настройки requests/limits, "
                               f"размер пула воркеров и наличие busy-loop/polling.", S["callout"])], bg=RED_BG, bar=RED))
story.append(callout([Paragraph(f"<b>3. Наблюдаемость стоит {n(obs_cpu, 1)} vCPU ({obs_cpu / TOTAL_CPU * 100:.0f} % CPU кластера).</b> signoz-exporter — "
                               f"{int(signoz['pods'])} подов по ~{fmt_cpu_cores(signoz['cpu_sum'] / signoz['pods'])} CPU = {n(signoz['cpu_sum'], 1)} vCPU; "
                               f"monitoring (Prometheus и др.) — {n(ns[ns.ns == 'monitoring'].iloc[0]['cpu_sum'], 1)} vCPU; fluentd-system — "
                               f"{n(ns[ns.ns == 'fluentd-system'].iloc[0]['cpu_sum'], 1)} vCPU. Это первый кандидат на оптимизацию (интервалы сбора, фильтры метрик, "
                               f"число экспортёров).", S["callout"])], bg=AMBER_BG, bar=AMBER))
big_heap_rows = big_heap.head(6)
story.append(callout([Paragraph(f"<b>4. Память: {len(big_heap)} подов с большим heap и почти нулевым CPU.</b> Например, "
                               f"{big_heap_rows.iloc[0]['workload']} — {fmt_mem(big_heap_rows.iloc[0]['mem'])} при {fmt_cpu_cores(big_heap_rows.iloc[0]['cpu'])} CPU; "
                               f"{big_heap_rows.iloc[1]['workload']} — {fmt_mem(big_heap_rows.iloc[1]['mem'])} при {fmt_cpu_cores(big_heap_rows.iloc[1]['cpu'])} CPU. "
                               f"Суммарно {fmt_mem(big_heap['mem'].sum())} ({big_heap['mem'].sum() / TOTAL_MEM * 100:.0f} % памяти кластера) занято подами, "
                               f"нагрузка CPU у которых < 100m. Похоже на JVM/Go-сервисы с избыточным Xmx или без memory limit — главный резерв по памяти.", S["callout"])], bg=AMBER_BG, bar=AMBER))
story.append(callout([Paragraph(f"<b>5. {IDLE_PODS} подов ({IDLE_PODS / TOTAL_PODS * 100:.0f} %) почти не потребляют CPU</b> (&lt; 5m), но занимают {fmt_mem(idle['mem'].sum())} памяти. "
                               f"Самый показательный неймспейс — consumer-aeb-dashboard: {int(aeb_dash['pods'])} подов, {n(aeb_dash['cpu_sum'], 2)} vCPU и {fmt_mem(aeb_dash['mem_sum'])} в сумме. "
                               f"Стоит проверить, не остаются ли в нём завершившиеся Job'ы, и консолидировать мелкие сервисы.", S["callout"])]))
story.append(callout([Paragraph(f"<b>6. Квоты.</b> По модели из раздела 6 суммарные квоты на кластер: requests.cpu ≈ <b>{n(SUM_Q_REQ_CPU, 0)} vCPU</b>, limits.cpu ≈ {n(SUM_Q_LIM_CPU, 0)} vCPU, "
                               f"requests.memory ≈ <b>{n(SUM_Q_REQ_MEM / 1024, 1)} GiB</b>, limits.memory ≈ {n(SUM_Q_LIM_MEM / 1024, 1)} GiB. Это ориентир: allocatable кластера должен быть не меньше "
                               f"суммы requests (иначе квоты не будут «помещаться»), а после оптимизации пунктов 2–4 значения можно ужать на 20–30 %.", S["callout"])], bg=GREEN_BG, bar=GREEN))

story.append(PageBreak())

# ===================== 2. Данные и методика =====================
story.append(heading("2. Данные и методика"))
story.append(heading("2.1. Что в выгрузке", 2))
story.append(P(f"Файл <font face='DejaVuMono' size='8'>vip_pods_avg_usage.csv</font> содержит {TOTAL_PODS} строк (без заголовка) с четырьмя полями: "
               f"неймспейс, имя пода, среднее потребление CPU в ядрах и среднее потребление памяти в MiB. Значения округлены до двух знаков, "
               f"поэтому «0.00» по CPU означает «меньше 5m» — под практически простаивает. Память — это working set (container_memory_working_set_bytes), "
               f"т. е. та величина, по которой ядро принимает решение об OOM-kill и которую учитывает eviction."))
story.append(P("Выгрузка соответствует типовым Prometheus-запросам к cAdvisor-метрикам kubelet (ниже). Период усреднения в файле не указан — "
               "далее все значения трактуются как «среднее за период наблюдения»."))

story.append(heading("2.2. PromQL: как получены данные и что дозапросить", 2))
story.append(P("Воспроизведение выгрузки (среднее по подам за период):"))
story.append(code_block(
    "# CPU, ядер — среднее за 7 дней по каждому поду\n"
    "avg_over_time(\n"
    "  sum by (namespace, pod) (\n"
    "    rate(container_cpu_usage_seconds_total{container!=\"\", container!=\"POD\"}[5m])\n"
    "  )[7d:5m]\n"
    ")\n"
    "\n"
    "# Память, MiB — среднее значение working set за 7 дней\n"
    "avg_over_time(\n"
    "  sum by (namespace, pod) (\n"
    "    container_memory_working_set_bytes{container!=\"\", container!=\"POD\"}\n"
    "  )[7d:5m]\n"
    ") / 1024 / 1024"))
story.append(P("Чего не хватает для полноценной картины квот и что нужно дозапросить (kube-state-metrics + cAdvisor):"))
story.append(code_block(
    "# Действующие requests/limits по неймспейсам (сравнить с фактом -> «красные» и «зелёные» запасы)\n"
    "sum by (namespace) (kube_pod_container_resource_requests{resource=\"cpu\"})\n"
    "sum by (namespace) (kube_pod_container_resource_limits{resource=\"memory\"})\n"
    "\n"
    "# Действующие квоты: лимит и использование\n"
    "kube_resourcequota{subresource=\"requests\", resource=\"cpu\", type=\"hard\"}\n"
    "kube_resourcequota{subresource=\"requests\", resource=\"cpu\", type=\"used\"}\n"
    "\n"
    "# Пики для лимитов: p95/max за период вместо среднего\n"
    "max_over_time(\n"
    "  sum by (namespace, pod) (rate(container_cpu_usage_seconds_total{container!=\"\", container!=\"POD\"}[5m]))[7d:5m]\n"
    ")\n"
    "max_over_time(\n"
    "  sum by (namespace, pod) (container_memory_working_set_bytes{container!=\"\", container!=\"POD\"})[7d:5m]\n"
    ")\n"
    "\n"
    "# Троттлинг CPU и OOM — проверить kyc-воркеров и «большие heap»\n"
    "sum by (namespace, pod) (rate(container_cpu_cfs_throttled_periods_total[5m]))\n"
    "  / sum by (namespace, pod) (rate(container_cpu_cfs_periods_total[5m]))\n"
    "sum by (namespace, pod) (kube_pod_container_status_last_terminated_reason{reason=\"OOMKilled\"})"))
story.append(P("Раздел 8 описывает, как использовать эти данные, чтобы уточнить рекомендации."))

story.append(heading("2.3. Ограничения и допущения", 2))
story.extend(bullets([
    "В выгрузке нет requests/limits подов и действующих ResourceQuota, поэтому отчёт <b>не сравнивает факт с текущими квотами</b>, а рассчитывает рекомендованные значения от наблюдаемого потребления.",
    "Среднее скрывает пики: для памяти лимиты, рассчитанные от среднего с коэффициентом 2,0, обычно достаточны, но для CPU и burst-нагрузок их стоит перепроверить по p95/max (раздел 8).",
    "Категории неймспейсов (инфраструктура / наблюдаемость / брокер / бизнес) определены вручную по именам; остальное отнесено к бизнес-приложениям.",
    "Имя workload'а восстановлено из имени пода (отрезан хэш ReplicaSet/DaemonSet или порядковый номер StatefulSet) — использовано только для группировки в таблицах.",
    "Ёмкость кластера (число узлов, allocatable) в данных отсутствует; выводы о «помещаемости» квот сделаны относительно сумм, а не относительно реального объёма.",
]))
story.append(Spacer(1, 4))

# ===================== 3. Общая картина =====================
story.append(heading("3. Общая картина по кластеру"))
summary_rows = [
    ["Показатель", "CPU", "Память"],
    ["Суммарное среднее потребление", f"{n(TOTAL_CPU, 1)} vCPU", f"{n(TOTAL_MEM / 1024, 1)} GiB"],
    ["Медиана на под", fmt_cpu_cores(MED_CPU), fmt_mem(MED_MEM)],
    ["Среднее на под", fmt_cpu_cores(TOTAL_CPU / TOTAL_PODS), fmt_mem(TOTAL_MEM / TOTAL_PODS)],
    ["Максимум на под", f"{n(df['cpu'].max(), 2)} vCPU ({df.loc[df['cpu'].idxmax(), 'workload']})", f"{fmt_mem(df['mem'].max())} ({df.loc[df['mem'].idxmax(), 'workload']})"],
    [f"Подов, дающих 50 % / 80 % / 90 % потребления", f"{CPU_50} / {CPU_80} / {CPU_90}", f"{MEM_50} / {MEM_80} / {MEM_90}"],
    ["Неймспейсов, дающих 50 % / 80 % потребления", f"{NS_CPU_50} / {NS_CPU_80}", f"{NS_MEM_50} / {NS_MEM_80}"],
    [f"Подов с CPU ≈ 0 (&lt; 5m)", f"{IDLE_PODS} ({IDLE_PODS / TOTAL_PODS * 100:.0f} %)", fmt_mem(idle["mem"].sum())],
]
story.append(table(summary_rows, [7.2 * cm, 5.3 * cm, 5.3 * cm], align_right_from=99, zebra=True))
story.append(Spacer(1, 6))
story.append(P(f"Системные неймспейсы (инфраструктура + наблюдаемость + брокер) — {int(cat.loc[['Инфраструктура', 'Наблюдаемость', 'Брокер'], 'pods'].sum())} подов — "
               f"потребляют {n(cat.loc[['Инфраструктура', 'Наблюдаемость', 'Брокер'], 'cpu'].sum(), 1)} vCPU "
               f"({cat.loc[['Инфраструктура', 'Наблюдаемость', 'Брокер'], 'cpu'].sum() / TOTAL_CPU * 100:.0f} %) и "
               f"{fmt_mem(cat.loc[['Инфраструктура', 'Наблюдаемость', 'Брокер'], 'mem'].sum())} "
               f"({cat.loc[['Инфраструктура', 'Наблюдаемость', 'Брокер'], 'mem'].sum() / TOTAL_MEM * 100:.0f} %). "
               f"Бизнес-приложения — {int(cat.loc['Бизнес-приложения', 'pods'])} подов, {n(cat.loc['Бизнес-приложения', 'cpu'], 1)} vCPU, {fmt_mem(cat.loc['Бизнес-приложения', 'mem'])}."))
story.append(img(FIG_CAT))
story.append(P("Рис. 1. Распределение потребления CPU и памяти между категориями неймспейсов.", "caption"))

story.append(img(FIG_HIST))
story.append(P("Рис. 2. Гистограммы распределения подов по среднему CPU (слева) и средней памяти (справа).", "caption"))
story.append(P(f"{IDLE_PODS / TOTAL_PODS * 100:.0f} % подов (&lt; 5m CPU) и ещё {int(((df['cpu'] >= 0.005) & (df['cpu'] < 0.05)).sum())} подов в диапазоне 5–50m — это мелкие сервисы, UI, sidecar'ы и джобы. "
               f"Они почти не влияют на CPU, но в сумме по памяти дают {fmt_mem(df[df['cpu'] < 0.05]['mem'].sum())}. "
               f"Основная нагрузка CPU — в «хвосте»: {int((df['cpu'] >= 1).sum())} подов с потреблением ≥ 1 ядра дают {n(df[df['cpu'] >= 1]['cpu'].sum(), 1)} vCPU "
               f"({df[df['cpu'] >= 1]['cpu'].sum() / TOTAL_CPU * 100:.0f} %). По памяти картина ровнее: {int((df['mem'] >= 200).sum())} подов с ≥ 200 MiB занимают "
               f"{fmt_mem(df[df['mem'] >= 200]['mem'].sum())} ({df[df['mem'] >= 200]['mem'].sum() / TOTAL_MEM * 100:.0f} %)."))

story.append(img(FIG_PARETO))
story.append(P("Рис. 3. Кривые концентрации: сколько подов (в порядке убывания потребления) формируют 50 / 80 / 90 % суммарного CPU и памяти.", "caption"))
story.append(P(f"CPU распределён крайне неравномерно: {CPU_50} подов из {TOTAL_PODS} ({CPU_50 / TOTAL_PODS * 100:.0f} %) дают половину процессорного времени. "
               f"Память распределена шире — {MEM_50} подов на 50 %, {MEM_80} на 80 %: здесь «виновников» больше, и это в основном JVM-сервисы с большим heap (раздел 5). "
               f"Практический вывод: квоты по CPU нужно в первую очередь выставлять топ-неймспейсам, по памяти — проверять лимиты у всех подов с потреблением &gt; 500 MiB."))

# ===================== 4. Топ потребителей =====================
story.append(heading("4. Кто потребляет: неймспейсы, workload'ы, поды"))
story.append(heading("4.1. Неймспейсы", 2))
story.append(P(f"Всего {TOTAL_NS} неймспейсов. Ниже — топ-15 по CPU: на них приходится {n(ns.head(15)['cpu_sum'].sum(), 1)} vCPU "
               f"({ns.head(15)['cpu_sum'].sum() / TOTAL_CPU * 100:.0f} % CPU кластера) и {fmt_mem(ns.head(15)['mem_sum'].sum())} памяти "
               f"({ns.head(15)['mem_sum'].sum() / TOTAL_MEM * 100:.0f} %). Полная таблица по всем неймспейсам — Приложение A.", "small"))
cat_short = {"Бизнес-приложения": "бизнес", "Инфраструктура": "инфра", "Наблюдаемость": "наблюд.", "Брокер": "брокер"}
rows = [["#", "Неймспейс", "Кат.", "Подов", "CPU, vCPU", "доля", "CPU<br/>на под", "CPU<br/>макс", "RAM", "доля", "RAM<br/>на под", "RAM<br/>макс"]]
for i, r in enumerate(ns.head(15).itertuples(), 1):
    rows.append([str(i), r.ns, cat_short[r.category], str(int(r.pods)), n(r.cpu_sum, 2), f"{r.cpu_sum / TOTAL_CPU * 100:.1f} %", fmt_cpu_cores(r.cpu_sum / r.pods),
                 fmt_cpu_cores(r.cpu_max), fmt_mem(r.mem_sum), f"{r.mem_sum / TOTAL_MEM * 100:.1f} %", fmt_mem(r.mem_sum / r.pods), fmt_mem(r.mem_max)])
story.append(table(rows, [0.75 * cm, 3.6 * cm, 1.5 * cm, 1.2 * cm, 1.4 * cm, 1.1 * cm, 1.3 * cm, 1.2 * cm, 1.5 * cm, 1.1 * cm, 1.3 * cm, 1.4 * cm], align_right_from=3))
story.append(P("Табл. 1. Топ-15 неймспейсов по CPU: суммарное потребление, доля кластера, удельное и максимальное потребление на под.", "caption"))
story.append(img(FIG_TOP_NS))
story.append(P("Рис. 4. Топ-15 неймспейсов по среднему потреблению CPU (вверху) и памяти (внизу). Цвет — категория неймспейса.", "caption"))

pf = ns[ns.ns == "pf-vip"].iloc[0]
story.append(P(f"<b>pf-vip</b> — главный потребитель памяти ({fmt_mem(pf['mem_sum'])}, {pf['mem_sum'] / TOTAL_MEM * 100:.0f} % кластера) и второй по CPU ({n(pf['cpu_sum'], 1)} vCPU). "
               f"Это {int(pf['pods'])} подов очередей (queue-default, queue-slow, queue-scoring, queue-night и др.) с типичным потреблением 250–950 MiB и 2–2,8 vCPU у самых нагруженных. "
               f"И kyc-kamkombank, и pf-vip — это очереди задач скоринга; вместе они дают {n(ns[ns.ns.isin(['pf-vip', 'kyc-kamkombank'])]['cpu_sum'].sum(), 1)} vCPU "
               f"({ns[ns.ns.isin(['pf-vip', 'kyc-kamkombank'])]['cpu_sum'].sum() / TOTAL_CPU * 100:.0f} % CPU кластера)."))
story.append(P(f"В десятке по памяти также несколько неймспейсов с 2–4 подами, но огромным потреблением на под: core-kamkombank ({fmt_mem(ns[ns.ns == 'core-kamkombank'].iloc[0]['mem_sum'])} на 4 пода), "
               f"core-report-vip ({fmt_mem(ns[ns.ns == 'core-report-vip'].iloc[0]['mem_sum'])} на 3), vi-bpm ({fmt_mem(ns[ns.ns == 'vi-bpm'].iloc[0]['mem_sum'])} на 6), "
               f"core-vip ({fmt_mem(ns[ns.ns == 'core-vip'].iloc[0]['mem_sum'])} на 8), core-vi ({fmt_mem(ns[ns.ns == 'core-vi'].iloc[0]['mem_sum'])} на 5). "
               f"Здесь квота по памяти должна строиться не от числа подов, а от реального heap каждого сервиса (раздел 5)."))

story.append(heading("4.2. Workload'ы", 2))
story.append(img(FIG_WL))
story.append(P("Рис. 5. Топ-12 workload'ов по суммарному CPU (сумма по всем репликам). Красным — workload'ы с 10 и более репликами. Подпись справа: число реплик × средний CPU на реплику.", "caption"))
kyc_def = wl[(wl.ns == "kyc-kamkombank") & (wl.workload == "kyc-queue-queue-default")].iloc[0]
pf_def = wl[(wl.ns == "pf-vip") & (wl.workload == "pf-queue-queue-default")].iloc[0]
story.append(P(f"На уровне workload'ов картина ещё концентрированнее: один Deployment <b>kyc-queue-queue-default</b> ({int(kyc_def.replicas)} реплик × {fmt_cpu_cores(kyc_def.cpu_mean)}) — "
               f"{n(kyc_def.cpu_sum, 1)} vCPU, это {kyc_def.cpu_sum / TOTAL_CPU * 100:.0f} % всего CPU кластера; <b>pf-queue-queue-default</b> — {n(pf_def.cpu_sum, 1)} vCPU. "
               f"Всего 5 workload'ов (kyc-queue-queue-*, pf-queue-queue-*, signoz-exporter, prometheus) дают {n(wl.head(5)['cpu_sum'].sum(), 1)} vCPU "
               f"({wl.head(5)['cpu_sum'].sum() / TOTAL_CPU * 100:.0f} %). Именно для них в первую очередь нужно выверить requests/limits и HPA."))

story.append(Spacer(1, 6))
story.append(heading("4.3. Отдельные поды", 2))
top_cpu = df.sort_values("cpu", ascending=False).head(15)
top_mem = df.sort_values("mem", ascending=False).head(15)
rows = [["#", "Неймспейс / workload", "CPU", "доля", "RAM", "доля"]]
for i, r in enumerate(top_cpu.itertuples(), 1):
    rows.append([str(i), f"{r.ns} / {r.workload}", fmt_cpu_cores(r.cpu), f"{r.cpu / TOTAL_CPU * 100:.1f} %", fmt_mem(r.mem), f"{r.mem / TOTAL_MEM * 100:.1f} %"])
story.append(table(rows, [0.8 * cm, 9.2 * cm, 1.6 * cm, 1.6 * cm, 2.1 * cm, 1.6 * cm], align_right_from=2))
story.append(P("Табл. 2. Топ-15 подов по среднему CPU.", "caption"))
rows = [["#", "Неймспейс / workload", "RAM", "доля", "CPU", "доля"]]
for i, r in enumerate(top_mem.itertuples(), 1):
    rows.append([str(i), f"{r.ns} / {r.workload}", fmt_mem(r.mem), f"{r.mem / TOTAL_MEM * 100:.1f} %", fmt_cpu_cores(r.cpu), f"{r.cpu / TOTAL_CPU * 100:.1f} %"])
story.append(table(rows, [0.8 * cm, 9.1 * cm, 1.9 * cm, 1.6 * cm, 1.8 * cm, 1.6 * cm], align_right_from=2))
story.append(P("Табл. 3. Топ-15 подов по средней памяти. Топ-30 по обоим показателям — Приложение B.", "caption"))
story.append(P(f"В топе по CPU — Prometheus ({fmt_cpu_cores(df.loc[df['cpu'].idxmax(), 'cpu'])}, {fmt_mem(df.loc[df['cpu'].idxmax(), 'mem'])}), воркеры очередей pf-vip и kyc-kamkombank и core-vip-core-0. "
               f"В топе по памяти — совершенно другие поды: {df.loc[df['mem'].idxmax(), 'workload']} занимает {fmt_mem(df['mem'].max())} при CPU {fmt_cpu_cores(df.loc[df['mem'].idxmax(), 'cpu'])}. "
               f"Раздел 5 разбирает эти два профиля."))

# ===================== 5. Профили нагрузки =====================
story.append(heading("5. Профили нагрузки и аномалии"))
story.append(img(FIG_SCATTER))
story.append(P("Рис. 6. Каждый под — точка (CPU × память, лог-шкалы). Подписаны самые показательные выбросы.", "caption"))
story.append(P("На плоскости CPU × память выделяются три типа подов:"))
story.extend(bullets([
    f"<b>«Горячие» CPU-потребители</b> (правый нижний угол и правая часть): воркеры очередей kyc-kamkombank, pf-vip, Prometheus, core-vip-core-0 — 1,5–4 vCPU при 150–1400 MiB. Именно они формируют 50 % CPU кластера.",
    f"<b>«Тяжёлые по памяти, холодные по CPU»</b> (левый верхний угол): {len(big_heap)} подов с ≥ 1 GiB и &lt; 100m CPU — core-kamkombank-core-0 ({fmt_mem(big_heap.iloc[0]['mem'])}), core-report-vip-core-0, "
    f"reports-service-baltcredit, kamkombank-auth, goodmoney-auth и др. Похоже на JVM с большим Xmx или сервисы без memory limit, держащие пул памяти «про запас».",
    f"<b>«Лёгкие»</b> (левый нижний угол): {IDLE_PODS} подов с CPU ≈ 0 и {int((df['mem'] < 64).sum())} подов с памятью &lt; 64 MiB — UI, адаптеры, resender'ы, мелкие Go/Python-сервисы.",
]))

story.append(img(FIG_STRIP))
story.append(P("Рис. 7. Средний CPU на под внутри топ-12 неймспейсов по CPU (каждая точка — под; 0 показан как 3m).", "caption"))
story.append(P(f"Рисунок 7 хорошо показывает <b>разные характеры нагрузки</b>. В kyc-kamkombank почти все {int(ns[ns.ns == 'kyc-kamkombank'].iloc[0]['pods'])} подов лежат в узкой полосе "
               f"{fmt_cpu_cores(kyc_workers['cpu'].min())}–{fmt_cpu_cores(kyc_workers['cpu'].max())} — нагрузка ровная и одинаковая на всех репликах, что типично либо для непрерывной обработки очереди, "
               f"либо для CPU-bound цикла, упирающегося в лимит (throttling). В pf-vip и signoz-exporter разброс шире, а в kube-system, monitoring, fs-vip большинство подов почти свободны, "
               f"а нагрузку несут 1–2 пода. Для квот это значит: в kyc-kamkombank квота должна быть пропорциональна числу реплик × {fmt_cpu_cores(kyc_workers['cpu'].mean())} с небольшим запасом, "
               f"а в остальных неймспейсах — считаться от суммы по подам, но с вниманием к max/под (см. Приложение A)."))

story.append(heading("5.1. Что стоит проверить в первую очередь", 2))
bh = big_heap.sort_values("mem", ascending=False)
rows = [["Под (неймспейс)", "RAM", "CPU", "Предположение", "Что сделать"]]
assump = {
    "core-kamkombank-core": ("Движок/core-сервис с heap ~8–11 GiB", "Проверить -Xmx / MaxRAMPercentage (или аналог), выставить memory limit, при необходимости уменьшить heap"),
    "core-report-vip-core": ("Отчётный core-сервис, heap ~6 GiB при простое", "То же; проверить, нужен ли такой heap постоянно"),
    "reports-service-baltcredit-report-deployment": ("Отчётный сервис, heap ~3 GiB", "Пересчитать heap под реальную нагрузку, задать limit"),
    "core-vi-core": ("Активный сервис: 3,5 GiB, CPU 1,6 vCPU", "Лимит памяти по p95, requests — от факта"),
    "core-vip-core": ("Активный сервис: 3,3 GiB, CPU 3,2 vCPU", "Лимит памяти по p95, requests — от факта"),
    "kamkombank-auth-auth-deployment": ("Сервис авторизации, ~2 GiB", "Пересчитать heap, задать limit"),
    "goodmoney-auth-goodmoney-auth-deployment": ("Сервис авторизации, ~1 GiB", "Пересчитать heap, задать limit"),
    "cashiro-report-report-deployment": ("Отчётный сервис, heap ~1,3 GiB", "Пересчитать heap, задать limit"),
}
for r in bh.head(7).itertuples():
    a = assump.get(r.workload, ("Большой heap при простое CPU", "Проверить настройки памяти и limits"))
    rows.append([f"{r.workload}<br/><font size='6.5' color='#64748b'>{r.ns}</font>", fmt_mem(r.mem), fmt_cpu_cores(r.cpu), a[0], a[1]])
story.append(table(rows, [5.0 * cm, 1.3 * cm, 1.2 * cm, 4.4 * cm, 5.9 * cm], align_right_from=99))
story.append(P(f"Табл. 4. Поды с большим потреблением памяти и низким CPU (≥ 1 GiB и &lt; 100m). Суммарно — {fmt_mem(big_heap['mem'].sum())}; "
               f"реалистичная экономия при корректном heap/limits — 30–50 % этого объёма.", "caption"))

# ===================== 6. Квоты =====================
story.append(heading("6. Рекомендации по ResourceQuota"))
story.append(heading("6.1. Модель расчёта", 2))
story.append(P("ResourceQuota ограничивает сумму requests/limits всех контейнеров неймспейса и число подов. Значения ниже рассчитаны от наблюдаемого среднего потребления "
               "по следующей модели; она сознательно простая и воспроизводимая, а коэффициенты подобраны так, чтобы квота не мешала нормальной работе (rolling update, HPA, всплески), "
               "но и не была «резиновой»."))

model_rows = [
    ["Параметр квоты", "Формула", "Обоснование"],
    ["requests.cpu", f"Σ по подам max(avg_cpu × {K_REQ_CPU}; {int(FLOOR_REQ_CPU * 1000)}m) × {K_NS}",
     "request ≈ 150 % среднего — типовой запас для QoS/HPA; пол 100m — чтобы мелкие поды оставались планируемыми; × 1,3 на неймспейс — surge при rolling update и запас под HPA"],
    ["limits.cpu", f"Σ по подам max(avg_cpu × {K_LIM_CPU}; {int(FLOOR_LIM_CPU * 1000)}m) × {K_NS}",
     "лимит = 300 % среднего допускает всплески без троттлинга. Если команда не хочет троттлинга — CPU limit можно не выставлять вовсе (квота по limits.cpu тогда не заполняется)"],
    ["requests.memory", f"Σ по подам max(avg_mem × {K_REQ_MEM}; {FLOOR_REQ_MEM} Mi) × {K_NS}",
     "память у JVM/Go-сервисов относительно стабильна, 150 % среднего достаточно; пол 64 Mi — минимальный реалистичный request"],
    ["limits.memory", f"Σ по подам max(avg_mem × {K_LIM_MEM}; {FLOOR_LIM_MEM} Mi) × {K_NS}",
     "200 % среднего защищает соседей от утечек, но не вызывает OOM-kill на обычных пиках; для сервисов из табл. 4 лимит лучше ставить по p95 после ревизии heap"],
    ["pods", f"ceil(pods × {K_PODS})", "место для surge при обновлениях, джобов и временного масштабирования"],
]
story.append(table(model_rows, [2.6 * cm, 5.4 * cm, 9.8 * cm], align_right_from=99))
story.append(P("Табл. 5. Модель расчёта квот. Все значения округляются вверх до «круглых» (CPU: 250m → 500m → 1 → 5; память: 64 Mi → 256 Mi → 512 Mi → 1 Gi).", "caption"))
story.append(P(f"<b>Суммарно по кластеру</b> модель даёт: requests.cpu ≈ <b>{n(SUM_Q_REQ_CPU, 0)} vCPU</b>, limits.cpu ≈ {n(SUM_Q_LIM_CPU, 0)} vCPU, "
               f"requests.memory ≈ <b>{n(SUM_Q_REQ_MEM / 1024, 1)} GiB</b>, limits.memory ≈ {n(SUM_Q_LIM_MEM / 1024, 1)} GiB — примерно в "
               f"{SUM_Q_REQ_CPU / TOTAL_CPU:.1f} × больше фактического среднего по CPU и в {SUM_Q_REQ_MEM / TOTAL_MEM:.1f} × по памяти. "
               f"Если allocatable кластера меньше суммы requests, квоты нужно либо ужимать после оптимизации (раздел 7), либо дифференцировать по приоритету неймспейсов."))

story.append(heading("6.2. Квоты по топ-неймспейсам", 2))
story.append(P("На рисунках 8–9 — фактическое среднее потребление против рекомендованных квот для топ-12 бизнес-неймспейсов по requests.cpu; в таблице 6 — точные значения для топ-25."))
story.append(img(FIG_QUOTA_CPU))
story.append(P("Рис. 8. CPU: фактическое среднее потребление против рекомендованных квот requests.cpu и limits.cpu.", "caption"))
story.append(img(FIG_QUOTA_MEM))
story.append(P("Рис. 9. Память: то же для requests.memory / limits.memory (те же топ-12 неймспейсов).", "caption"))
rows = [["Неймспейс", "Подов", "CPU факт", "RAM факт", "req. cpu", "lim. cpu", "req. memory", "lim. memory", "pods"]]
qt_full = ns[~ns["ns"].isin(INFRA_NS)].sort_values("q_req_cpu", ascending=False).head(25)
for r in qt_full.itertuples():
    rows.append([r.ns, str(int(r.pods)), n(r.cpu_sum, 1), fmt_mem(r.mem_sum), yaml_cpu(r.q_req_cpu), yaml_cpu(r.q_lim_cpu), yaml_mem(r.q_req_mem), yaml_mem(r.q_lim_mem), str(int(r.q_pods))])
story.append(table(rows, [3.9 * cm, 1.3 * cm, 1.6 * cm, 1.6 * cm, 1.9 * cm, 1.9 * cm, 2.1 * cm, 2.1 * cm, 1.2 * cm], align_right_from=1))
story.append(P("Табл. 6. Рекомендуемые квоты для топ-25 неймспейсов по requests.cpu (без инфраструктурных). Полный список — Приложение A и resourcequota-recommendations.yaml.", "caption"))

story.append(heading("6.3. Пример манифеста и LimitRange", 2))
ex = ns[ns.ns == "kyc-kamkombank"].iloc[0]
story.append(P(f"Пример для самого «тяжёлого» неймспейса — <b>kyc-kamkombank</b> (факт {n(ex['cpu_sum'], 1)} vCPU / {fmt_mem(ex['mem_sum'])}, {int(ex['pods'])} подов):"))
story.append(code_block(quota_doc(ex).rstrip()))
story.append(P("Чтобы квота по requests/limits была осмысленной, у контейнеров должны быть проставлены ресурсы. Там, где их нет, поможет LimitRange со значениями по умолчанию. "
               f"Значения ниже рассчитаны по перцентилям потребления по всему кластеру: request = 75-й перцентиль ({fmt_cpu_cores(P75_CPU)} CPU / {fmt_mem(P75_MEM)}), "
               f"limit = 95-й перцентиль ({fmt_cpu_cores(P95_CPU)} / {fmt_mem(P95_MEM)}) — так большинство контейнеров «без ресурсов» получают разумные значения по умолчанию. "
               "LimitRange применяется только к контейнерам без явных requests/limits; для однородных неймспейсов (например, kyc-kamkombank) лучше задать собственные значения по медиане из Приложения A:"))
story.append(code_block(
    "apiVersion: v1\n"
    "kind: LimitRange\n"
    "metadata:\n"
    "  name: default-limits\n"
    "  namespace: <namespace>\n"
    "spec:\n"
    "  limits:\n"
    f"    - type: Container\n"
    f"      defaultRequest:                  # применяется, если у контейнера нет request\n"
    f"        cpu: {yaml_cpu(LR_REQ_CPU):<8}              # p75 по кластеру — {fmt_cpu_cores(P75_CPU)}\n"
    f"        memory: {yaml_mem(LR_REQ_MEM):<8}          # p75 по кластеру — {fmt_mem(P75_MEM)}\n"
    f"      default:                        # применяется, если у контейнера нет limit\n"
    f"        cpu: {yaml_cpu(LR_LIM_CPU):<8}              # p95 по кластеру — {fmt_cpu_cores(P95_CPU)}\n"
    f"        memory: {yaml_mem(LR_LIM_MEM):<8}          # p95 по кластеру — {fmt_mem(P95_MEM)}\n"
    f"      max:\n"
    f"        cpu: \"4\"\n"
    f"        memory: 12Gi"))
story.extend(bullets([
    "Квота применяйте <b>после</b> того, как в подах выставлены requests/limits (или после установки LimitRange и перезапуска подов), иначе requests-квота не будет отражать реальность.",
    "Для неймспейсов с HPA закладывайте в квоту максимум реплик: pods-квота = max(replicas) × (1 + maxSurge) + джобы.",
    "Для инфраструктурных неймспейсов (kube-system, kube-flannel, longhorn-system, ingress-nginx, …) квоты в YAML вынесены в отдельный блок: применяйте только после согласования с командой платформы и с запасом не ниже ×2.",
    "Начните с наблюдения: примените квоты с запасом, затем в течение 1–2 недель сравнивайте kube_resourcequota used/hard с фактом и ужимайте.",
]))

# ===================== 7. Оптимизация =====================
story.append(heading("7. Что можно оптимизировать"))
story.append(P("Ниже — основные кандидаты на оптимизацию, упорядоченные по потенциальному эффекту. Все оценки основаны на средних значениях из выгрузки; "
               "для подтверждения перед внедрением стоит посмотреть p95 и метрики троттлинга/OOM (раздел 2.2)."))
kyc_share = kyc["cpu"].sum() / TOTAL_CPU * 100
rows = [["#", "Наблюдение", "Цифры", "Рекомендация", "Ожидаемый эффект"]]
opt = [
    ("Воркеры очередей kyc-kamkombank постоянно нагружены",
     f"{len(kyc_workers)} подов × ~{fmt_cpu_cores(kyc_workers['cpu'].mean())} = {n(kyc['cpu'].sum(), 1)} vCPU ({kyc_share:.0f} % CPU кластера)",
     "Проверить container_cpu_cfs_throttled_periods_total (упор в limit?), сравнить requests/limits с фактом, оценить число реплик и наличие HPA, проверить busy-loop/polling в consumer'ах",
     f"При устранении упора в лимит или сокращении реплик на 30 % — экономия ~{n(kyc['cpu'].sum() * 0.3, 0)} vCPU"),
    ("Экспортёр наблюдаемости дорогой",
     f"signoz-exporter: {int(signoz['pods'])} подов × ~{fmt_cpu_cores(signoz['cpu_sum'] / signoz['pods'])} = {n(signoz['cpu_sum'], 1)} vCPU; весь стек — {n(obs_cpu, 1)} vCPU ({obs_cpu / TOTAL_CPU * 100:.0f} %)",
     "Увеличить интервалы сбора (30 s → 60 s), отфильтровать неиспользуемые метрики (metric_relabel_configs / drop), уменьшить число экспортёров, проверить retention и дедупликацию",
     f"Экономия 30–50 % стека = {n(obs_cpu * 0.3, 0)}–{n(obs_cpu * 0.5, 0)} vCPU"),
    ("Большой heap при низком CPU",
     f"{len(big_heap)} подов, {fmt_mem(big_heap['mem'].sum())} ({big_heap['mem'].sum() / TOTAL_MEM * 100:.0f} % памяти кластера)",
     "Ревизия -Xmx / MaxRAMPercentage / GOMEMLIMIT, выставить memory limits по p95, для отчётных сервисов — оценить необходимость постоянного heap",
     f"Экономия {fmt_mem(big_heap['mem'].sum() * 0.3)}–{fmt_mem(big_heap['mem'].sum() * 0.5)} памяти"),
    ("Много почти пустых подов",
     f"{IDLE_PODS} подов с CPU &lt; 5m ({IDLE_PODS / TOTAL_PODS * 100:.0f} %), {fmt_mem(idle['mem'].sum())} памяти; consumer-aeb-dashboard — {int(aeb_dash['pods'])} подов",
     "Проверить завершившиеся Job-поды (kubectl get pods --field-selector=status.phase=Succeeded), консолидировать мелкие сервисы, пересмотреть реплики UI",
     f"Меньше объектов API и {fmt_mem(idle['mem'].sum() * 0.3)} памяти; ускорение планирования"),
    ("pf-vip — крупный потребитель памяти",
     f"{int(pf['pods'])} подов, {fmt_mem(pf['mem_sum'])} ({pf['mem_sum'] / TOTAL_MEM * 100:.0f} % памяти), отдельные воркеры — до {fmt_mem(pf['mem_max'])}",
     "Сравнить memory limit воркеров с фактом, проверить утечки/кэш в queue-slow/queue-default, рассмотреть queue-night как эластичный workload",
     f"Экономия {fmt_mem(pf['mem_sum'] * 0.2)} при коррекции лимитов"),
    ("Нет данных о requests/limits и пиках",
     "выгрузка содержит только средние значения",
     "Дозапросить kube_pod_container_resource_requests/limits, kube_resourcequota used/hard и max_over_time (раздел 2.2), повторить расчёт по p95",
     "Квоты с точностью ±10 % вместо ±30 %"),
]
for i, (o, c, r, e) in enumerate(opt, 1):
    rows.append([str(i), o, c, r, e])
story.append(table(rows, [0.5 * cm, 3.6 * cm, 4.6 * cm, 5.4 * cm, 3.7 * cm], align_right_from=99))
story.append(P("Табл. 7. Кандидаты на оптимизацию, упорядоченные по потенциальному эффекту.", "caption"))
story.append(P(f"Суммарный потенциал: порядка <b>{n(kyc['cpu'].sum() * 0.3 + obs_cpu * 0.4, 0)} vCPU</b> и <b>{fmt_mem(big_heap['mem'].sum() * 0.4 + pf['mem_sum'] * 0.2)}</b> памяти "
               f"(≈ {(kyc['cpu'].sum() * 0.3 + obs_cpu * 0.4) / TOTAL_CPU * 100:.0f} % CPU и {(big_heap['mem'].sum() * 0.4 + pf['mem_sum'] * 0.2) / TOTAL_MEM * 100:.0f} % памяти кластера) "
               f"без изменения бизнес-логики — только настройками requests/limits, heap и интервалов сбора метрик. После этого квоты из раздела 6 можно пересчитать и уменьшить."))

# ===================== 8. Следующие шаги =====================
story.append(heading("8. План внедрения квот"))
story.append(P("Квоты имеет смысл вводить поэтапно: сначала привести в порядок requests/limits в подах, затем применить квоты с запасом и ужать их по факту. "
               "Предлагаемый порядок действий по неделям:"))
steps = [
    ("Неделя 1. Дозапросить данные.", "Собрать requests/limits (kube_pod_container_resource_*), действующие квоты (kube_resourcequota) и пики (max_over_time за 7–14 дней) по PromQL из раздела 2.2. Сопоставить с Приложением A: где requests &gt; 2 × факт — завышены, где requests &lt; 1,2 × факта — риск OOM/eviction."),
    ("Неделя 1–2. Ревизия ресурсов в подах.", "Для топ-10 неймспейсов из табл. 6 выставить requests/limits по модели (раздел 6.1): request = 1,5 × среднего, limit = 3 × среднего по CPU и 2 × по памяти (или без CPU limit). Для подов из табл. 4 — ревизия heap. Добавить LimitRange с default'ами туда, где ресурсы не проставлены."),
    ("Неделя 2. Применить квоты с запасом.", "Применить манифесты из resourcequota-recommendations.yaml, увеличив значения на 30–50 % относительно расчётных (или использовать limits.* как есть, а requests.* с запасом). Инфраструктурные неймспейсы — по согласованию с платформой."),
    ("Недели 3–4. Наблюдение.", "Сравнивать kube_resourcequota{type=\"used\"} с {type=\"hard\"} (дашборд «Quota utilization»), отслеживать kube_pod_container_status_last_terminated_reason{reason=\"OOMKilled\"} и container_cpu_cfs_throttled_periods_total. Тревоги: used/hard &gt; 85 %, появление FailedCreate из-за квоты (kube_pod_status_phase / события exceeded quota)."),
    ("Неделя 4+. Ужатие.", "После оптимизаций раздела 7 пересчитать квоты по p95 и уменьшить на 20–30 %. Закрепить процесс: новая версия отчёта — ежемесячно, автоматический пересчёт по скрипту build_report.py."),
]
rows = [["Этап", "Действия"]]
for a, b in steps:
    rows.append([a, b])
story.append(table(rows, [4.3 * cm, 13.5 * cm], align_right_from=99))

# ===================== Приложение A (landscape) =====================
story.append(NextPageTemplate("landscape"))
story.append(PageBreak())
story.append(heading("Приложение A. Полная таблица по неймспейсам"))
story.append(P("Факт — суммарные средние значения по неймспейсу; медиана и максимум — на под. Квоты рассчитаны по модели раздела 6.1. "
               "Инфраструктурные неймспейсы помечены категорией «Инфраструктура» — квоты для них применять только после согласования.", "small"))
rows = [["Неймспейс", "Категория", "Подов", "CPU факт", "CPU медиана", "CPU макс", "RAM факт", "RAM медиана", "RAM макс", "req. cpu", "lim. cpu", "req. memory", "lim. memory", "pods"]]
cat_short = {"Бизнес-приложения": "Бизнес", "Инфраструктура": "Инфраструктура", "Наблюдаемость": "Наблюдаемость", "Брокер": "Брокер"}
for r in ns.sort_values("cpu_sum", ascending=False).itertuples():
    rows.append([r.ns, cat_short[r.category], str(int(r.pods)), n(r.cpu_sum, 2), fmt_cpu_cores(r.cpu_med), fmt_cpu_cores(r.cpu_max), fmt_mem(r.mem_sum), fmt_mem(r.mem_med),
                 fmt_mem(r.mem_max), yaml_cpu(r.q_req_cpu), yaml_cpu(r.q_lim_cpu), yaml_mem(r.q_req_mem), yaml_mem(r.q_lim_mem), str(int(r.q_pods))])
rows.append(["<b>ИТОГО</b>", "", f"<b>{TOTAL_PODS}</b>", f"<b>{n(TOTAL_CPU, 1)}</b>", "", "", f"<b>{fmt_mem(TOTAL_MEM)}</b>", "", "",
             f"<b>{n(SUM_Q_REQ_CPU, 0)}</b>", f"<b>{n(SUM_Q_LIM_CPU, 0)}</b>", f"<b>{fmt_mem(SUM_Q_REQ_MEM)}</b>", f"<b>{fmt_mem(SUM_Q_LIM_MEM)}</b>", f"<b>{int(ns['q_pods'].sum())}</b>"])
story.append(table(rows, [4.4 * cm, 2.8 * cm, 1.3 * cm, 1.7 * cm, 1.5 * cm, 1.5 * cm, 1.8 * cm, 1.6 * cm, 1.6 * cm, 1.7 * cm, 1.7 * cm, 2.0 * cm, 2.0 * cm, 1.3 * cm], align_right_from=2))
story.append(P("Табл. A1. Все неймспейсы кластера, упорядоченные по CPU. «Факт» — сумма средних по неймспейсу; медиана и максимум — на под. Квоты — по модели раздела 6.1.", "caption"))
story.append(NextPageTemplate("main"))
story.append(PageBreak())

# ===================== Приложение B =====================
story.append(heading("Приложение B. Топ-30 подов"))
story.append(heading("B.1. По CPU", 2))
rows = [["#", "Под", "Неймспейс", "CPU", "RAM", "доля CPU"]]
for i, r in enumerate(df.sort_values("cpu", ascending=False).head(30).itertuples(), 1):
    rows.append([str(i), r.workload, r.ns, fmt_cpu_cores(r.cpu), fmt_mem(r.mem), f"{r.cpu / TOTAL_CPU * 100:.1f} %"])
story.append(table(rows, [0.8 * cm, 6.5 * cm, 4.5 * cm, 1.6 * cm, 1.6 * cm, 1.6 * cm], align_right_from=3))
story.append(heading("B.2. По памяти", 2))
rows = [["#", "Под", "Неймспейс", "RAM", "CPU", "доля RAM"]]
for i, r in enumerate(df.sort_values("mem", ascending=False).head(30).itertuples(), 1):
    rows.append([str(i), r.workload, r.ns, fmt_mem(r.mem), fmt_cpu_cores(r.cpu), f"{r.mem / TOTAL_MEM * 100:.1f} %"])
story.append(table(rows, [0.8 * cm, 6.5 * cm, 4.5 * cm, 1.6 * cm, 1.6 * cm, 1.6 * cm], align_right_from=3))
story.append(Spacer(1, 10))
story.append(Spacer(1, 6))
story.append(callout([Paragraph("<b>Как обновлять отчёт.</b> Скрипт <font face='DejaVuMono' size='8'>build_report.py</font> читает CSV, строит графики, PDF и YAML с квотами. "
                                "Достаточно выгрузить свежие данные по PromQL из раздела 2.2 в тот же формат и перезапустить — все таблицы, цифры и рекомендации пересчитаются автоматически.", S["callout"])], bg=GREEN_BG, bar=GREEN))
story.append(P(f"Отчёт сформирован {REPORT_DATE} по данным vip_pods_avg_usage.csv ({TOTAL_PODS} подов, {TOTAL_NS} неймспейсов). "
               f"Генератор: build_report.py (pandas, matplotlib, reportlab). Сопутствующий файл: resourcequota-recommendations.yaml.", "small"))

doc = ReportDoc(PDF_PATH, pagesize=A4, leftMargin=MARGIN_LR, rightMargin=MARGIN_LR, topMargin=MARGIN_TOP, bottomMargin=MARGIN_BOTTOM,
                title="Сводный отчёт: потребление ресурсов и ResourceQuota в Kubernetes", author="api-suggest / reports", subject="k8s quota")
doc.multiBuild(story)

print("PDF:", PDF_PATH)
print("YAML:", YAML_PATH)
print(f"pods={TOTAL_PODS} ns={TOTAL_NS} cpu={TOTAL_CPU:.2f} mem={TOTAL_MEM:.0f}Mi")
print(f"quotas: req.cpu={SUM_Q_REQ_CPU:.0f} lim.cpu={SUM_Q_LIM_CPU:.0f} req.mem={SUM_Q_REQ_MEM:.0f}Mi lim.mem={SUM_Q_LIM_MEM:.0f}Mi")
