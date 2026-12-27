"""注入卡片的 UI 样式（av-*），不依赖 aqt。

样式与 `docs/reference/语音判题-UI预览.html` 中的 `av-*` 部分保持一致：
  - 正面录音条 #av-front：待机/录音中/待确认/已提交 四态由 data-state 驱动 LED 颜色；
  - 反面判分盒 #av-back-box：加载态（spinner + 阶段文案）、结果态（逐空行 / 总体 / 建议评分）、
    降级标注、异常文案、未录音中性提示；
  - 夜间模式 .nightMode 下的对应配色。

控制器在 card_will_show（reviewQuestion / reviewAnswer）时把本样式追加进卡片 HTML，
正面额外追加录音条与脚本，反面由 on_show_answer 通过 JS 注入盒子本身。
"""
from __future__ import annotations

_UI_CSS = """
/* ---------- 正面录音条 ---------- */
/* 宽度对齐模板 .ag-card：max-width 760 + 左右 padding 20*2 + border 1*2 = 802px 外宽 */
#av-front {
  box-sizing: border-box;
  width: 100%; max-width: 802px; margin: 14px auto 0;
  display: flex; align-items: center; gap: 10px;
  padding: 8px 14px; min-height: 44px;
  background: #FFF9E6; border: 1px solid #B4B2A9; border-radius: 8px;
  font-family: inherit; font-size: 13px; line-height: 1.4;
  color: #2C2C2A; text-align: left;
}
#av-front .av-led {
  flex: 0 0 auto; width: 12px; height: 12px; border-radius: 50%;
  background: #B4B2A9;
}
#av-front[data-state="recording"] .av-led { background: #D85A30; }
#av-front[data-state="confirming"] .av-led { background: #EF9F27; }
#av-front[data-state="submitted"] .av-led { background: #1D9E75; }

.av-btn {
  appearance: none; -webkit-appearance: none;
  border: none; background: transparent;
  padding: 6px 10px; border-radius: 6px;
  font: inherit; font-size: 14px; font-weight: 500; color: #2C2C2A;
  cursor: pointer; line-height: 1.3;
}
.av-btn:hover { background: rgba(0, 0, 0, 0.05); }
.av-btn:disabled { color: #9A9890; cursor: default; background: transparent; }
.av-btn-yes { background: #1D9E75; color: #FFFFFF; padding: 6px 20px; }
.av-btn-yes:hover { background: #178763; }
.av-btn-no { background: #FFFFFF; border: 1px solid #B4B2A9; padding: 6px 20px; }
.av-btn-no:hover { background: #F5F4F0; }

.av-front-status { margin-left: auto; font-size: 12px; color: #5F5E5A; white-space: nowrap; }
.av-front-timer {
  font-size: 12px; color: #5F5E5A; white-space: nowrap;
  font-variant-numeric: tabular-nums;
}
#av-front[data-state="idle"] .av-front-timer { visibility: hidden; }
#av-front[data-state="confirming"] .av-front-timer { margin-left: 0; }
#av-front[data-state="recording"] .av-front-status,
#av-front[data-state="confirming"] .av-front-status,
#av-front[data-state="submitted"] .av-front-status { margin-left: auto; }

/* ---------- 反面判分盒（单一容器） ---------- */
#av-back-box {
  box-sizing: border-box;
  width: 100%; max-width: 802px; margin: 14px auto 0;
  padding: 14px 16px;
  background: #FFF9E6; border: 1px solid #B4B2A9; border-radius: 8px;
  font-family: inherit; font-size: 13px; line-height: 1.6;
  color: #2C2C2A; text-align: left;
}
#av-back-box[data-state="no_record"] {
  background: transparent; border: none; padding: 12px 2px 4px;
}
.av-norecord { color: #888780; font-size: 12px; text-align: center; }

/* 加载态：逐行 append 时间线（已完成行 ✓ + 耗时，进行中行 spinner + 计时 + 分片进度） */
.av-stages { display: flex; flex-direction: column; gap: 7px; }
.av-stage-row { display: flex; align-items: center; gap: 10px; min-height: 22px; }
.av-stage-row > .av-spinner { flex: 0 0 auto; width: 18px; height: 18px; }
.av-stage-check {
  flex: 0 0 auto; width: 18px; height: 18px; border-radius: 50%;
  background: #1D9E75; color: #FFFFFF;
  font-size: 11px; font-weight: 700; line-height: 1;
  display: inline-flex; align-items: center; justify-content: center;
}
.av-spinner {
  flex: 0 0 auto; width: 18px; height: 18px; border-radius: 50%;
  border: 2px solid #B4B2A9; border-top-color: #378ADD;
  animation: av-spin 0.8s linear infinite;
}
@keyframes av-spin { to { transform: rotate(360deg); } }
.av-stage-text { font-size: 13px; color: #2C2C2A; white-space: nowrap; }
.av-stage-row.done .av-stage-text { color: #5F5E5A; }
.av-stage-timer { font-variant-numeric: tabular-nums; }
/* 转写分片进度 (x/x) */
.av-stage-progress {
  font-variant-numeric: tabular-nums; font-weight: 600;
  color: #378ADD; margin-left: 2px;
}
.av-stage-row.done .av-stage-progress { color: #1D9E75; }

/* 结果态 */
.av-head { display: flex; align-items: baseline; gap: 12px; margin-bottom: 6px; }
.av-head-title { flex: 0 0 auto; font-size: 13px; font-weight: 600; color: #2C2C2A; }

.av-item {
  position: relative; display: flex; align-items: baseline; flex-wrap: wrap;
  gap: 2px 10px; padding: 6px 0 6px 16px;
}
.av-item::before {
  content: ""; position: absolute; left: 0; top: 12px;
  width: 8px; height: 8px; border-radius: 50%; background: #888780;
}
.av-item.av-correct::before { background: #1D9E75; }
.av-item.av-partial::before { background: #BA7517; }
.av-item.av-wrong::before { background: #D85A30; }
.av-item-blank { font-size: 12px; font-weight: 600; color: #2C2C2A; white-space: nowrap; }
.av-item-expected { font-size: 12px; color: #5F5E5A; }
.av-item-verdict { margin-left: auto; font-size: 12px; font-weight: 600; color: #5F5E5A; white-space: nowrap; }
.av-item.av-correct .av-item-verdict { color: #0F6E56; }
.av-item.av-partial .av-item-verdict { color: #854F0B; }
.av-item.av-wrong .av-item-verdict { color: #A32D2D; }
.av-item-reason { flex-basis: 100%; font-size: 12px; color: #5F5E5A; }

.av-summary {
  margin-top: 8px; padding-top: 10px;
  border-top: 1px solid #B4B2A9;
  font-size: 12px; color: #5F5E5A;
}
.av-suggested { margin-top: 4px; font-size: 12px; color: #5F5E5A; }
.av-suggested b { color: #2C2C2A; font-weight: 600; }
.av-degraded {
  display: inline-block; margin-top: 8px; padding: 2px 10px;
  font-size: 12px; color: #854F0B;
  background: #FAEEDA; border: 1px solid #F0D9A8; border-radius: 999px;
}

/* 异常态 */
.av-error { font-size: 13px; color: #A32D2D; overflow-wrap: anywhere; }

/* ---------- 夜间模式 ---------- */
.nightMode #av-front,
.nightMode #av-back-box { background: #2A2418; border-color: #6B5830; color: #F3E6C4; }
.nightMode #av-back-box[data-state="no_record"] { background: transparent; border: none; }
.nightMode #av-front .av-led { background: #8A7A55; }
.nightMode #av-front[data-state="recording"] .av-led { background: #FF8A6B; }
.nightMode #av-front[data-state="confirming"] .av-led { background: #F0B25A; }
.nightMode #av-front[data-state="submitted"] .av-led { background: #4FC79E; }
.nightMode .av-btn { color: #F3E6C4; }
.nightMode .av-btn:hover { background: rgba(255, 255, 255, 0.08); }
.nightMode .av-btn:disabled { color: #9C8F6E; }
.nightMode .av-btn-no { background: transparent; border-color: #6B5830; }
.nightMode .av-btn-no:hover { background: rgba(255, 255, 255, 0.08); }
.nightMode .av-btn-yes { background: #2E9C7A; color: #FFFFFF; }
.nightMode .av-front-status,
.nightMode .av-front-timer,
.nightMode .av-item-expected,
.nightMode .av-item-reason,
.nightMode .av-summary,
.nightMode .av-suggested,
.nightMode .av-norecord { color: #B6A479; }
.nightMode .av-suggested b,
.nightMode .av-item-blank,
.nightMode .av-stage-text,
.nightMode .av-head-title { color: #F3E6C4; }
.nightMode .av-spinner { border-color: #6B5830; border-top-color: #7FB8F0; }
.nightMode .av-stage-check { background: #2E9C7A; color: #FFFFFF; }
.nightMode .av-stage-row.done .av-stage-text { color: #B6A479; }
.nightMode .av-stage-progress { color: #7FB8F0; }
.nightMode .av-stage-row.done .av-stage-progress { color: #4FC79E; }
.nightMode .av-item::before { background: #8A7A55; }
.nightMode .av-item.av-correct::before { background: #4FC79E; }
.nightMode .av-item.av-partial::before { background: #E0A03C; }
.nightMode .av-item.av-wrong::before { background: #FF8A6B; }
.nightMode .av-item.av-correct .av-item-verdict { color: #7FD8B4; }
.nightMode .av-item.av-partial .av-item-verdict { color: #F0B25A; }
.nightMode .av-item.av-wrong .av-item-verdict { color: #FF9A80; }
.nightMode .av-summary { border-top-color: #6B5830; }
.nightMode .av-degraded { color: #F0B25A; background: #4A3A18; border-color: #6B5830; }
.nightMode .av-error { color: #FF9A80; }
"""


def build_ui_style() -> str:
    """返回注入卡片的 <style> 片段（id="av-ui-style"）。"""
    return '<style id="av-ui-style">' + _UI_CSS + "</style>"
