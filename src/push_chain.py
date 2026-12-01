# -*- coding: utf-8 -*-
"""
一条命令跑完「销售出库单 → 应收单 → 增值税专用发票 → 凭证」整链
=================================================================
把 2026-09-21 广源包装集团那次手工下推的全过程参数化，以后换客户只换参数。

用法示例
--------
# 只看不写（筛选+读明细+算分摊，验证口径对不对）
python src/push_chain.py --customer 广源包装集团 \
    --bill-nos XSCKD-105-202608-0121,XSCKD-105-202609-0020 --dry-run

# 按日期区间筛（FDate），分摊扣款 2733.5 并对齐到实际开票金额，全链跑完
python src/push_chain.py --customer 广源包装集团 \
    --date-from 2026-08-21 --date-to 2026-09-20 \
    --discount 2733.5 --target-notax 266824.88 --target-tax 34687.22 \
    --biz-date 2026-09-30 --invoice-date 2026-09-30 \
    --step voucher --yes

# ★ 专票默认「分录不合并」（2026-11-01 起）：专票行数 = 应收单行数，逐行原值搬运，
#   三项金额天然精确相等；不再需要 --no-invoice-merge（旧命令仍兼容，传了无副作用）
python src/push_chain.py ...

# ★ 对照实验：同一张已审核应收单，只重跑「下推专票」这一段（不建应收单）
python src/push_chain.py --ar-no AR105-202609-0004 --step invoice --yes

# ★ 同一单位多张应收单 → 合并下推**一张**发票（2026-11-02 华淳/广源实测）
#   前提：① 同客户（跨客户直接报错）；② 每张都**尚未下推**（已开票的行会被金蝶静默跳过，SF-78）
python src/push_chain.py --ar-no "AR105-202610-0046,AR105-202610-0050" \
    --biz-date 2026-10-31 --invoice-date 2026-10-31 --step voucher --yes
python src/write_digest.py --ar-no "AR105-202610-0046,AR105-202610-0050" \
    --company 桐乡市华淳贸易有限公司 --go

# ★ 一条命令跑到底（2026-11-02 起）：凭证 → 摘要 → 其他业务收入核算维度
#   原理：step_voucher 保留了「凭证生成报告列表」（瞬时单槽），write_digest 的入口就是它，
#   所以紧接着调子进程能接上；失败会明确提示「凭证已生成、别重跑」，只补摘要即可。
python src/push_chain.py --ar-no "AR105-202610-0046,AR105-202610-0050" \
    --customer 桐乡市华淳贸易有限公司 \
    --biz-date 2026-10-31 --invoice-date 2026-10-31 --step voucher --yes --with-digest

参数速查
--------
  --bill-nos      指定出库单号（逗号分隔）；给了它就不按日期筛
  --date-from/--date-to  按【日期 FDate】区间筛（用户口径：单据日期，非账务日期）
  --discount      扣款总额（价税合计口径）。给了就按行含税占比分摊到折扣额
                  ★ 录金蝶为正数；下推表里给的负数会自动取绝对值
  --target-notax / --target-tax  实际开票的不含税/税额。给了就闭环对齐到这两个值
  --biz-date / --invoice-date    业务日期 / 发票日期（专票），如 2026-09-30
  --checker       复核人（默认取 config.rules.invoice_checker）
  --step          跑到哪一步为止：receivable | invoice | voucher(默认，全链)
  --invoice-merge 用「分录合并」下推专票（**不建议**；默认不合并，故一般不用传任何参数）
  --ar-no         复用已有应收单号（跳过筛选/建单，只跑 invoice/voucher）
  --with-digest   ★ 凭证生成后接着写摘要 + 改 6051.* 核算维度（内部调 write_digest.py）
  --digest-company 摘要开头的单位全称（默认取 --customer，再退化为从应收单反查）
                  ★ 逗号分隔多张 = 同一单位多张应收单合并开一张票：
                    --ar-no "AR105-202610-0046,AR105-202610-0050"
                    行数期望取服务端明细行数合计、三项金额按多张合计精确校验
  --yes           放行不可逆动作（保存/提交/审核/生成凭证）
  --dry-run       只读不写：筛选 + 读明细 + 打印分摊结果，不点任何保存/下推
  --no-clean-tabs 结束后不清标签页

与 run.py 的区别
----------------
  run.py         —— 走 Excel 驱动（一张表多组客户，批量、可回写结果）
  push_chain.py  —— 走命令行参数（临时一单、现场补做、验算口径），
                    不依赖 Excel，适合"就这一家客户、就这一笔扣款"的场景
两者共用同一套 KingdeeUI 方法与 discount.py 计算模块。
"""
import argparse
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from playwright.sync_api import sync_playwright  # noqa: E402
from common import load_config, abs_path, Logger, Guard, GuardError, shot, pick_page  # noqa: E402
from steps import KingdeeUI  # noqa: E402
from discount import to_d  # noqa: E402

CFG = load_config()
log = Logger(abs_path("logs", CFG), name="push_chain")
SHOT_DIR = abs_path("screenshots", CFG)
# ★★ 2026-10-03 修复：**必须把「凭证生成报告列表」一起保留**。
#   为什么：改摘要那一步（`write_digest.py`）的入口就是这张报告列表：
#     报告列表 → 选行「查看业务凭证」→ 业务凭证列表 →「查看总账凭证」→「凭证 - 修改」。
#   而这张列表**不能由搜索打开**（实测搜「凭证生成报告列表」「业务凭证列表」都 0 结果），
#   它**只能由「生成凭证」动作自动弹出**。
#   ⇒ 一旦这里把它关掉，摘要就再也改不了（重跑批量还会把单据再推一遍，绝对不能这么干）。
#   `run.py` 的顺序是对的（先改摘要、后清场）；`push_chain` 里改摘要发生在**它返回之后**，
#   所以只能靠"别关"来保证。下一家的 pre_clean 会把它清掉，不会累积。
KEEP_TABS = ["销售出库单列表", "凭证生成报告列表"]


def parse_args():
    ap = argparse.ArgumentParser(description="金蝶下推链一条命令（出库单→应收单→专票→凭证）")
    ap.add_argument("--customer", default="", help="客户名（用于日志与核对，不参与筛选）")
    ap.add_argument("--bill-nos", default="", help="出库单号，逗号分隔")
    ap.add_argument("--date-from", default="", help="日期 FDate 起（YYYY-MM-DD）")
    ap.add_argument("--date-to", default="", help="日期 FDate 止（YYYY-MM-DD）")
    ap.add_argument("--discount", type=float, default=None, help="扣款总额（分摊到折扣额；录金蝶为正数，负数自动取绝对值）")
    ap.add_argument("--target-notax", default="", help="实际开票不含税金额")
    ap.add_argument("--target-tax", default="", help="实际开票税额")
    ap.add_argument("--target-all", default="", help="实际开票价税合计（★ 三个数精确到分时必传，用于交叉校验）")
    ap.add_argument("--biz-date", default="", help="业务日期 YYYY-MM-DD")
    ap.add_argument("--invoice-date", default="", help="发票日期 YYYY-MM-DD")
    ap.add_argument("--checker", default="", help="复核人")
    ap.add_argument("--step", choices=["receivable", "invoice", "voucher"],
                    default="voucher", help="跑到哪一步为止")
    # ★ 2026-11-01 默认改为「不合并」：合并会把同物料多行合成一行，
    #   ① 专票行数 ≠ 应收单行数 → 「行数对得上」这条硬校验用不了；
    #   ② 合并后金蝶可能按汇总金额重算税额 → 不含税/税额各差几分；
    #   ③ 出了差要判断是「漏行」还是「合并」，多一层歧义。
    #   不合并 = 逐行原值搬运，三项金额天然精确相等，校验也是最硬的。
    ap.add_argument("--invoice-merge", action="store_true",
                    help="用「分录合并」下推专票（**不建议**：行数不再一一对应、税额可能被重算）。"
                         "默认不合并。")
    ap.add_argument("--no-invoice-merge", action="store_true",
                    help="（兼容旧命令，已是默认行为，传了也无副作用）")
    ap.add_argument("--ar-no", default="",
                    help="复用已有应收单号（只跑 --step invoice/voucher 时用，跳过出库单筛选与建单）。"
                         "★ 支持逗号分隔多张：'AR1,AR2' = 同一单位多张应收单合并下推**一张**专票"
                         "（跨客户会直接报错；各单须均未下推过）")
    ap.add_argument("--yes", action="store_true", help="放行不可逆动作")
    ap.add_argument("--with-digest", action="store_true",
                    help="★ 凭证生成后**接着**写摘要 + 修正其他业务收入(6051.*)核算维度，"
                         "一条命令跑完整链（内部调 write_digest.py，失败会明确告知别重跑）")
    ap.add_argument("--digest-company", default="",
                    help="摘要开头的单位全称（默认取 --customer，再退化为从应收单反查）")
    ap.add_argument("--skip-detail", action="store_true",
                    help="★ 只写摘要、不动其他业务收入(6051.*)核算维度（维度留人工改）。"
                         "仅与 --with-digest 配合有效，会透传给 write_digest.py")
    ap.add_argument("--dry-run", action="store_true", help="只读不写")
    ap.add_argument("--no-clean-tabs", action="store_true", help="结束后不清标签")
    return ap.parse_args()


def _money(x):
    return f"{to_d(x):,.2f}"


# ------------------------------------------------------------------
# ★ 单号回读兜底（2026-09-22 提速）
#   现象：保存后 `read_bill_fields(["FBillNo"])` 常读不到 →「(单号未读到)」
#        → step_voucher 拿不到专票号直接 RuntimeError，整链断掉，
#          只能人工跑 find_ar.py 查号、再 --ar-no 续跑（一次来回 1~2 分钟）。
#   修法：读不到就用**只读查询**（ExecuteBillQuery，零副作用）反查。
#        优先级：来源出库单号精确关联 > 客户+时间窗最近一条。
#        兜底命中一律 WARN 留痕 —— 多人共用账套时不静默。
# ------------------------------------------------------------------
def _read_no(ui, field="FBillNo"):
    try:
        return str((ui.read_bill_fields([field]) or {}).get(field) or "").strip()
    except Exception as e:  # noqa: BLE001
        log.warn(f"界面读取 {field} 异常：{str(e)[:60]}")
        return ""


def _backfill_no(ui, kind, since, customer=None, src_bills=None, tries=4, gap_ms=1500):
    """界面读不到单号时的兜底反查。返回单号或空串。"""
    from kdquery import KdQuery
    for i in range(tries):
        try:
            kq = KdQuery(ui.page)
            if kind == "ar" and src_bills:
                for b in src_bills:
                    hits = [h for h in kq.ar_by_source_bill(b) if h]
                    if hits:
                        log.warn(f"★ 界面未读到应收单号 → 按来源出库单 {b} 精确反查到 {hits}")
                        return hits[-1]
            rs = kq.latest_ar(customer, since, top=5) if kind == "ar" \
                else kq.latest_iv(since, top=5)
            if rs:
                n = str(rs[0].get("FBillNo") or "")
                if n:
                    log.warn(f"★ 界面未读到单号 → 按创建时间反查（{since} 之后）得 {n}"
                             f"；候选 {[str(x.get('FBillNo')) for x in rs]} —— 请核对确认是本次这张")
                    return n
        except Exception as e:  # noqa: BLE001
            log.warn(f"反查单号第 {i+1} 次失败：{str(e)[:80]}")
        if i < tries - 1:
            ui.page.wait_for_timeout(gap_ms)
        else:
            log.err("反查单号失败：界面读不到、服务端也查不到 —— 停止，请人工核对后再续跑")
    return ""


def _since_str(minutes=3):
    """给反查用的时间窗起点（比"现在"往前推几分钟，容忍保存与落库的延迟）。"""
    from datetime import datetime, timedelta
    return (datetime.now() - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


# ------------------------------------------------------------------
# ★★ 2026-10-03：**专票号必须能被服务端反证**（SF-55 家族的读端 bug）
#   现象（AR105-202609-0108 扬州祥恒）：step_invoice 保存后 `_read_no` 读到的是
#   **上一家**的专票号（SVINV00034032，实际自己是 …033）——`read_bill_fields` 用弱可见性
#   `filter(vis)[0]`，命中了**后台标签页**里同名 `-FBILLNO-EDITOR_c` 控件（DOM 里上一家的
#   专票页还在）。于是 step_voucher 勾的是别人的单 → 界面弹「所选单据已生成总账凭证」→
#   **凭证根本没生成，报告却照样是「0 错误」**（静默失败，只有服务端金额反查才看得出来）。
#   修法：拿到专票号后**用来源应收单反查专票**（权威判据），不符就改用反查结果。
#   —— 与 SF-55 同一课：**回读要读能反证的东西，不要读被写对象/被读对象自己**。
# ------------------------------------------------------------------
def _verify_iv_no(ui, inv_no, ar_no, tries=3, gap_ms=1200, expect_all=None):
    """用服务端反查校验专票号：必须能从来源应收单 `FSrcBillNo` 反查到。不符则纠正。

    多张应收单合并成一张票时，候选里会同时出现**该客户以前开的票**（例如红字合并前
    的那张蓝票），所以传 `expect_all` 时只保留「价税合计 == 期望值」的候选。
    """
    ars = _split_ars(ar_no)
    if not ars:
        return inv_no
    from kdquery import KdQuery
    cond = _ar_cond(ars, "FSrcBillNo")
    hits = []
    for i in range(1, max(1, tries) + 1):
        try:
            hits = [str(x.get("FBillNo")) for x in
                    (KdQuery(ui.page).rows("IV_SALESIC", "FBillNo", cond, top=200) or [])]
            hits = list(dict.fromkeys(hits))          # 一张票多行 → 去重保序
        except Exception as e:  # noqa: BLE001
            log.warn(f"专票号反查（来源应收单 {ar_no}）第 {i} 次失败：{str(e)[:90]}")
            hits = []
        if hits:
            break
        if i < tries:
            ui.page.wait_for_timeout(gap_ms)
    if not hits:
        log.warn(f"★ 反查不到 {ar_no} 下推的专票（界面读到 {inv_no!r}）—— 保留界面值，"
                 f"但下游勾单前请人工确认")
        return inv_no
    if expect_all is not None and len(hits) > 1:
        keep = []
        for h in hits:
            try:
                rows = KdQuery(ui.page).rows("IV_SALESIC", "FBillNo,FALLAMOUNT",
                                             f"FBillNo = '{h}'", top=5000)
                tot = sum(to_d(r["FALLAMOUNT"]) for r in rows)
            except Exception:  # noqa: BLE001
                continue
            if tot == to_d(expect_all):
                keep.append(h)
        if keep:
            if len(keep) > 1:
                log.warn(f"反查匹配到多张同额专票 {keep}（该应收单曾重推过），取最新一张")
            hits = keep
        else:
            log.warn(f"反查候选 {hits} 中没有价税合计 == {_money(to_d(expect_all))} 的票")
    if inv_no and inv_no not in hits:
        log.warn(f"★★ 界面读到的专票号 {inv_no} 与来源应收单 {ar_no} **对不上**"
                 f"（服务端反查 = {hits}）→ 以服务端为准，改用 {hits[-1]}")
    elif not inv_no:
        log.warn(f"★ 界面未读到专票号 → 按来源应收单 {ar_no} 反查到 {hits[-1]}")
    return hits[-1]


# ------------------------------------------------------------------
# ★★ 2026-10-03：保存后**服务端回读**应收单的业务日期 / 到期日（权威判据）
#   为什么必须有：SF-55 那次 7 家的业务日期落在"今天"（10-03），
#   界面日志却写着「填写 FDATE = 2026-09-30 [kendoDatePicker]」——
#   **界面回显与日志都不算数**，只有 `ExecuteBillQuery` 回读算数。
#   单号年月 = 业务日期年月（已实测：`AR105-202609-0092..0097` 的 FDate 全 = 2026-09-30），
#   所以这条校验还能解释/预防"单号月份不对"。
# ------------------------------------------------------------------
def verify_ar_biz_date(ui, ar_no, want, tries=3, gap_ms=1500):
    """回读刚保存的应收单日期。不符 → 抛错（在推专票之前拦下，避免错误沿链扩散）。"""
    if not ar_no or not want:
        return None
    from kdquery import KdQuery
    k_want = str(want).strip().replace("/", "-")
    kq = KdQuery(ui.page)
    got = {}
    for i in range(1, max(1, tries) + 1):
        try:
            rows = kq.rows("AR_receivable", "FBillNo,FDate", f"FBillNo = '{ar_no}'", top=5)
        except Exception as e:  # noqa: BLE001
            log.warn(f"服务端回读 {ar_no} 业务日期第 {i} 次失败：{str(e)[:110]}")
            rows = []
        if rows:
            got["FDate"] = str(rows[0].get("FDate") or "")[:10]
            break
        ui.page.wait_for_timeout(gap_ms)
    if not got.get("FDate"):
        log.warn(f"服务端回读 {ar_no} 未取到行（可能刚落库）—— 已跳过，批量末尾用 "
                 f"verify_batch 兜底复核")
        return None

    # 到期日：字段名不确定，逐个候选试（失败不致命，仅记录）
    for fld in ("FENDDATE_H", "FENDDATE", "FDUEDATE"):
        try:
            r2 = kq.rows("AR_receivable", f"FBillNo,{fld}", f"FBillNo = '{ar_no}'", top=5)
            if r2:
                got[fld] = str(r2[0].get(fld) or "")[:10]
                break
        except Exception:  # noqa: BLE001
            continue

    due = next((v for k, v in got.items() if k != "FDate" and v), "")
    if got["FDate"] == k_want:
        log.ok(f"服务端回读 {ar_no}：业务日期 {got['FDate']} ✓"
               + (f" / 到期日 {due}" if due else "（到期日字段未取到）"))
        return got["FDate"]
    raise RuntimeError(
        f"★ 服务端回读**日期不符**：{ar_no} 业务日期 = {got['FDate']}，应为 {k_want}"
        f"（到期日 {due or '未取到'}）。这会让单号年月变成 -{got['FDate'][:4]}{got['FDate'][5:7]}-，"
        f"**已停止，不再下推专票/凭证**（SF-55）。请人工确认后处理这张应收单，再重跑。")


def verify_ar_line_amount(ui, ar_no, src_nos, tries=3, gap_ms=1500):
    """保存后逐行回读：每行价税合计必须能由「来源出库单价 × 本行数量 − 本行折扣」解释。

    为什么需要（SF-64，2026-10-31）：
      「金额对齐」只写金额列（FNOTAXAMOUNTFOR_D / FTAXAMOUNTFOR_D），不动数量与单价，
      所以能靠 `Σ(数量×单价) ≠ Σ行金额` 事后查出「补数式对齐」的痕迹（SF-63 的指纹）。
      **但那个指纹是当前前端实现赠送的，不是设计保证。**
      真人**双击**「不含税金额」输入时，金蝶会**反算单价**（docs/界面结构速查.md 实测），
      一旦对齐改走那条路径，金额就完全自洽了：Σ(数量×单价) = 行金额、
      单头金额 = 来源出库金额，内部算术判据全部失效，账面上再也看不出
      「少了一行、摊进了别处」。
      历史数据里确实已经有这种单：AR105-202608-0088（南京济丰）的含税单价是
      16.500232 / 12.700073 / 21.900076 这类「金额÷数量」反算出的 6 位小数。
      ⇒ 唯一还站得住的判据是**与来源单据勾稽**，而不是单据内部自洽。

    判据（逐行，容差 0.50）：
        来源出库单价 × 本行数量 − 本行折扣额  ≈  本行价税合计
      出库单同 (单号, 物料) 有多行不同价时，任一价满足即可。
      容差 0.50 是实测标定：AR105-202608-0088 那类「折扣分摊 → 单价被反算成
      6 位小数」的合法单，逐行差 0.08~0.12（反算精度损失）；而真正的摊平/改价
      都是几百上千量级（杰翙 2,400、AR-0074 3,000），差两个数量级。

    实测回测（2026-07~10）：
      · AR105-202608-0088（折扣分摊反算单价）→ 最大差 0.12，通过；
      · AR105-202607-0074（四色黑 19.5→16.5，改价 3,000）→ 报出；
      · AR105-202610-0018（杰翙，漏行摊平 2,400，单价未变）→ 报出。
      ⇒ 改金额、改单价两条路径**都被这一条覆盖**。
    手工单 / 部分下推找不到源行的只计数跳过，不误拦。
    """
    if not ar_no or not src_nos:
        return None
    from kdquery import KdQuery
    kq = KdQuery(ui.page)

    ar_rows = []
    for i in range(1, max(1, tries) + 1):
        try:
            ar_rows = kq.rows("AR_receivable",
                              "FBillNo,FMaterialId.FName,FPriceQty,FTaxPrice,"
                              "FALLAMOUNTFOR_D,FDISCOUNTAMOUNTFOR,FSourceBillNo",
                              f"FBillNo = '{ar_no}'", top=500)
        except Exception as e:  # noqa: BLE001
            log.warn(f"服务端回读 {ar_no} 明细第 {i} 次失败：{str(e)[:110]}")
            ar_rows = []
        if ar_rows:
            break
        ui.page.wait_for_timeout(gap_ms)
    if not ar_rows:
        log.warn(f"服务端回读 {ar_no} 明细未取到行 —— 逐行金额校验已跳过")
        return None

    src_price = {}
    for no in src_nos:
        try:
            rows = kq.rows("SAL_OUTSTOCK", "FBillNo,FMaterialId.FName,FTaxPrice",
                           f"FBillNo = '{no}'", top=500)
        except Exception as e:  # noqa: BLE001
            log.warn(f"读来源出库单 {no} 单价失败（跳过该单）：{str(e)[:90]}")
            continue
        for r in rows:
            k = (str(r.get("FBillNo") or ""), str(r.get("FMaterialId.FName") or ""))
            src_price.setdefault(k, set()).add(round(float(r.get("FTaxPrice") or 0), 6))

    bad, miss, ok = [], 0, 0
    for r in ar_rows:
        k = (str(r.get("FSourceBillNo") or ""),
             str(r.get("FMaterialId.FName") or ""))
        want = src_price.get(k)
        if not want:
            miss += 1
            continue
        qty = float(r.get("FPriceQty") or 0)
        amt = float(r.get("FALLAMOUNTFOR_D") or 0)
        disc = float(r.get("FDISCOUNTAMOUNTFOR") or 0)
        # 行金额必须能由「来源单价 × 本行数量 − 本行折扣」解释（容差 0.50，
        # 见 docstring：合法反算单最大 0.12，真摊平 ≥ 数百）
        if any(abs(p * qty - disc - amt) <= 0.50 for p in want):
            ok += 1
        else:
            bad.append((k[1], qty, amt, disc, sorted(want),
                        round(float(r.get("FTaxPrice") or 0), 6)))

    log.info(f"逐行金额回读：可解释 {ok} 行 / 不符 {len(bad)} 行 / 源行未匹配 {miss} 行"
             f"（来源单 {len(src_nos)} 张）")
    if bad:
        for m, q, amt, disc, prices, px in bad[:5]:
            expect = "；".join(f"{p * q - disc:,.2f}" for p in prices)
            log.err(f"  行金额不符：{m} 数量 {q:g} 折扣 {disc:,.2f} "
                    f"行金额 {amt:,.2f}（按出库单价应为 {expect}），当前单价 {px}")
        raise RuntimeError(
            f"★ 应收单 {ar_no} 有 {len(bad)} 行金额无法由来源出库单解释"
            f"（例：{bad[0][0]} 数量 {bad[0][1]:g}、行金额 {bad[0][2]:,.2f}、"
            f"出库单价 {bad[0][4]}）。说明差额被摊进了金额或单价 —— 若摊进单价，"
            f"单据内部会变得完全自洽，事后无法用 Σ(数量×单价) 反查。"
            f"**已停止，不再下推专票/凭证**，请人工核对这张应收单（SF-64）。")
    return ok


# ------------------------------------------------------------------
# 步骤 0：出库单列表筛选 + 勾选
# ------------------------------------------------------------------
def filter_outstock(ui, args):
    # ★ 先清掉重复的同名**列表**标签。金蝶 SPA 里同名标签会互相干扰：实测两个
    #   「销售出库单列表」并存时，过滤条件被读到另一个标签的实例上，
    #   结果 4 张单只筛出 3 张（静默漏单，最容易造成账实不符）。
    #
    # ★★ 2026-10-03 修复（本批剩余 8 家「第一家就挂、且家家都挂」的死锁根因）：
    #   原逻辑是 `if len(tabs) != len(set(tabs)): close_all_tabs(keep_names=[])`
    #   —— **一发现任何同名标签就清空全部标签**。可界面上会**永久驻留**
    #   两个关不掉的孤儿草稿页「应收单 - 新增」（内容面板已销毁、✕ 点了无反应，
    #   实测 `locator.click` 也无效），于是：
    #     ① 孤儿造成"有重复标签" → 清空全部标签，**把「销售出库单列表」也关掉**
    #     ② 只能退回顶部搜索重开 → 而此刻**激活页是一张单据表单**，
    #        它的 `.kd-form-collapse-container` 浮层正好盖住搜索结果条目
    #        → `locator.click` 报 `intercepts pointer events` 超时
    #     ③ ⇒ 第一家就失败；下一家重复同样的循环 → 连败熔断
    #   修法：
    #     ① 判重只看**列表类**标签（`…列表`），孤儿草稿页（`- 新增/- 修改`）不算；
    #     ② 无论如何**永远保留**「销售出库单列表」这个锚点；
    #     ③ 同名锚点只留一个（逐个关掉多余的），而不是清空全部。
    ANCHOR = "销售出库单列表"
    tabs = ui.tabs()
    names = [(t.get("text") or "").strip() for t in tabs]
    same_anchor = [t for t in tabs if (t.get("text") or "").strip() == ANCHOR]
    list_dupes = {x for x in names if x.endswith("列表") and names.count(x) > 1}

    if len(same_anchor) > 1:
        log.warn(f"有 {len(same_anchor)} 个「{ANCHOR}」标签，只留最后 1 个，其余关掉")
        for t in same_anchor[:-1]:
            try:
                ui.close_tab(t)
            except Exception as e:  # noqa: BLE001
                log.warn(f"关重复锚点标签失败：{type(e).__name__}: {str(e)[:80]}")
        ui.page.wait_for_timeout(1200)
    elif list_dupes - {ANCHOR}:
        log.warn(f"发现重复的列表标签 {sorted(list_dupes)} —— "
                 f"清掉非锚点标签（**保留 {ANCHOR}**）")
        ui.close_all_tabs(keep_names=[ANCHOR], quiet=True)
        ui.page.wait_for_timeout(1200)

    ui.open_outstock_list()
    bill_nos = [b.strip() for b in (args.bill_nos or "").split(",") if b.strip()]
    if bill_nos:
        log.info(f"按单据编号筛选 {len(bill_nos)} 张：{bill_nos}")
        ui.set_bill_no_filter(bill_nos)
        want = bill_nos
    elif args.date_from and args.date_to:
        log.info(f"按日期(FDate)筛选 {args.date_from} ~ {args.date_to}")
        ui.set_date_filter(args.date_from, args.date_to, field="FDate")
        want = None
    else:
        raise SystemExit("必须给 --bill-nos 或 --date-from/--date-to 之一")

    rows = ui.grid_all_rows() or []
    # 注意：出库单列表是**明细级扁平表**（一张单 N 个物料 = N 行），行数 ≠ 单据数
    bills = {str(r.get("FBILLNO") or "").strip() for r in rows if r.get("FBILLNO")}
    log.info(f"筛选后 {len(rows)} 行明细，覆盖 {len(bills)} 张单据")
    if not rows:
        raise SystemExit("筛选后没有任何出库单，停止")

    # ★ 硬校验：期望单据必须一张不少、也不能多出别的单
    if want:
        missing = [b for b in want if not any(b in x for x in bills)]
        extra = [x for x in bills if not any(w in x for w in want)]
        if missing or extra:
            log.err(f"筛选结果与预期不符 —— 缺 {missing}，多 {extra}")
            log.err("停止：少推/多推单据都会造成账实不符，请人工核对后再跑")
            raise SystemExit(3)
        log.ok(f"单据核对通过：{len(bills)} 张全部命中")

    if args.customer:
        custs = {str(r.get("FCUSTOMERID_FNAME") or "") for r in rows}
        if custs != {args.customer}:
            # ★★ 2026-10-28 硬拦截（苏州山鹰错账根因）：以前这里只 warn 不拦，
            #   --customer 和 --bill-nos 错配时（customer 写苏州山鹰、bill-no 却是
            #   安徽济丰的 0129），金额被 target 强制对齐、客户跟着出库单走，
            #   结果生成了「客户=安徽济丰、金额=苏州山鹰」的错账应收单。
            #   ⇒ 改成 SystemExit 硬停，客户对不上绝不往下推。
            shot(ui.page, SHOT_DIR, "customer_mismatch", log)
            log.err(f"客户核对失败：筛选结果客户是 {sorted(custs)}，"
                    f"与 --customer {args.customer!r} 不一致")
            log.err("停止：--customer 与 --bill-nos/日期筛出的单据客户不符，"
                    "可能单号写错。请核对后重跑（宁可挂起，不推错账）。")
            raise SystemExit(4)
        log.ok(f"客户核对一致：{args.customer}")

    log.info(f"清空选中前，当前已选 {ui.selected_count()} 行")
    ui.clear_selection()
    if want:
        sel = ui.select_rows(want)
    else:
        sel = ui.select_all_rows()
    real = ui.selected_count()
    log.info(f"勾选结果：命中 {sel} 行；真实选中 {real}")
    # ★★ 2026-10-31 硬护栏（SF-58 出库单侧，杰翙 AR-0018 复盘）：
    #   7 张单 39 行明细，日志实测「命中 39 行 / 真实选中 38 行」，旧代码只 WARN 就继续下推
    #   → 应收单少 1 行（TLA8白浆 200kg / 2,400.00），随后「金额对齐」把这 2,123.87
    #     摊进 seq=7 那行不含税 → 表面金额与下推表一致、数量却少 200kg（静默错账）。
    #   ⇒ 勾选不齐一律先「表头全选」重试，仍不齐就**抛错停下**，绝不带着漏行往下推。
    if real != sel:
        log.warn(f"逐行勾选漏行（{real}/{sel}，疑虚拟滚动截断），改用表头全选重勾")
        ui.clear_selection()
        sel2 = ui.select_all_rows()
        real = ui.selected_count()
        log.info(f"全选后：本期选中 {sel2} 行，真实选中 {real}")
        sel = sel2
    if real != sel:
        shot(ui.page, SHOT_DIR, "outstock_select_truncated", log)
        log.err(f"出库单勾选行数不符：命中 {sel} 行，真实选中 {real} 行（漏 {sel - real} 行）")
        log.err("停止：下推会漏行；漏行后「金额对齐」会把差额摊到别的行，"
                "造成金额对、数量错。请人工核对后重跑。")
        raise RuntimeError(
            f"出库单勾选不齐：命中 {sel} 行，真实选中 {real} 行 —— 拒绝下推")
    return rows, sel


# ------------------------------------------------------------------
# 步骤 1：下推应收单（含折扣分摊 / 金额对齐）
# ------------------------------------------------------------------
def step_receivable(ui, args, outstock_rows):
    ui.push_to_receivable(merge=True)
    if not ui.activate_tab("应收单 - 新增", timeout_ms=10000):
        raise RuntimeError("没等到「应收单 - 新增」标签，下推可能失败")
    ui.page.wait_for_timeout(2500)

    # ★ 2026-10-03（防御性兜底，非根因）：实测界面上明细每行都有物料、无空行，
    #   报错「第1行分录 物料必录」实为金蝶数据层分录/金额联动重算未收敛所致。
    #   这里仍删一遍空行作兜底（万一有脏行），但真正防「物料必录」靠的是
    #   save_bill(check_error=True) 在保存后检测报错弹窗并 raise（不再静默错账）。
    ui.detail_drop_empty_rows("receivable")

    if args.biz_date:
        # ★ 2026-10-03（SF-55）：此调用**只认前台表单 + 写后回读**，不一致会重写/抛错。
        #   `linked="FENDDATE_H"` 是**关键**：实测 7/7 完全相关 ——
        #   到期日跟着变 → 保存后服务端业务日期正确；到期日不跟 → 保存后落成"今天"、
        #   单号年月错成 -202610-（widget 回读此时**看不出来**，它总是显示新值）。
        ui.fill_bill_field("FDATE", args.biz_date, linked="FENDDATE_H")
        d1 = (ui.read_foreground_field("FDATE") or {}).get("val")
        d2 = (ui.read_foreground_field("FENDDATE_H") or {}).get("val")
        log.info(f"应收单业务日期 = {args.biz_date}  →  界面回读 FDATE={d1!r} / 到期日={d2!r}")

    detail = ui.detail_amounts("receivable")
    log.info(f"应收单明细 {len(detail)} 行，价税合计 {_money(sum(r['all'] for r in detail))}")
    for i, r in enumerate(detail[:3], 1):
        log.info(f"  行{i}: seq={r['seq']} 价税合计={_money(r['all'])} 不含税={_money(r['notax'])}")

    base_amt = sum(r["all"] for r in detail)
    src_nos = []          # 来源出库单号（保存后「单价同源」回读要用，须在函数级可见）
    if args.customer and outstock_rows:
        # ★★ 2026-10-28 金额一致性硬护栏（安徽济丰错账根因 2/2）：
        #   安徽济丰出库单 119906.17，下推应收单明细却只有 49035.38（差 70870.79），
        #   旧代码这里只打日志不拦 → 错账落库。
        #
        #   「来源出库单价税合计」权威口径 = 服务端 SAL_OUTSTOCK.FBillAllAmount（单头）。
        #   ⚠️ 不能用界面列表的 FALLAMOUNTFOR / FALLAMOUNTFOR_D：
        #      - docs/界面结构速查.md 记「SAL_OUTSTOCK.FALLAMOUNTFOR 不存在」；
        #      - grid_all_rows() 的出库单列表是明细级扁平表，dataSource 里根本没有
        #        价税合计列（实测字段仅 FDATE/FBILLNO/FCUSTOMERID_FNAME/物料等）。
        #   所以从 outstock_rows 提取去重单据号，逐张查 FBillAllAmount 再求和。
        try:
            from kdquery import KdQuery
            _kq = KdQuery(ui.page)
            src_nos = sorted({str(r.get("FBILLNO") or "").strip()
                              for r in outstock_rows if r.get("FBILLNO")})
            ob = to_d(0)
            missing_src = []
            for _no in src_nos:
                _sr = _kq.rows("SAL_OUTSTOCK", "FBillNo,FBillAllAmount",
                               f"FBillNo = '{_no}'", top=5)
                if _sr and _sr[0].get("FBillAllAmount") is not None:
                    ob += to_d(_sr[0].get("FBillAllAmount") or 0)
                else:
                    missing_src.append(_no)
            if missing_src:
                log.warn(f"服务端查不到这些出库单的价税合计（跳过该部分核对）：{missing_src}")
            if ob:
                log.info(f"来源出库单价税合计 {_money(ob)} vs 应收单明细 {_money(base_amt)}"
                         f"（差 {_money(base_amt - ob)}）")
                # ★ 容差 = 0：正常下推应收单明细价税合计应**精确等于**来源出库单价税合计
                #   （明细 1:1 继承，四舍五入已在源头做过）。有差 = 漏行/错单，直接停。
                if base_amt != ob:
                    log.err(f"金额核对失败：来源出库单价税合计 {_money(ob)} "
                            f"vs 应收单明细 {_money(base_amt)}，差 {_money(base_amt - ob)}")
                    log.err("停止：下推后应收单金额与来源出库单不一致（可能漏行/错单），"
                            "不保存、不下推。请人工核对后重跑。")
                    raise RuntimeError(
                        f"应收单金额核对不通过：出库单 {ob:.2f} vs 应收单 {base_amt:.2f} "
                        f"（差 {base_amt - ob:+.2f}）")

                # ★★ 2026-10-31 追加（SF-63）：金额相等 ≠ 行数相等。
                #   杰翙 AR-0018：出库单 39 行，勾选漏 1 行 → 应收单 38 行、少 TLA8白浆 200kg，
                #   但「金额对齐」把差额 2,123.87 摊给 seq=7 → 价税合计分毫不差、数量少 200kg。
                #   ⇒ 行数与数量必须与来源出库单同源；不等即停（对齐之前就该拦住）。
                _cnt, _qty = 0, 0.0
                for _no in src_nos:
                    _er = _kq.rows("SAL_OUTSTOCK", "FBillNo,FRealQty",
                                   f"FBillNo = '{_no}'", top=500)
                    _cnt += len(_er)
                    _qty += sum(float(x.get("FRealQty") or 0) for x in _er)
                _ar_qty = 0.0
                for _r in detail:
                    _raw = _r.get("raw") or {}
                    for _k in ("FPRICEQTY", "FQTY", "FPRICEQTY_D"):
                        if _raw.get(_k) not in (None, ""):
                            try:
                                _ar_qty += float(str(_raw[_k]).replace(",", ""))
                                break
                            except (TypeError, ValueError):
                                continue
                log.info(f"来源出库单 {_cnt} 行 / 数量 {_qty:g} vs 应收单 {len(detail)} 行"
                         f" / 数量 {_ar_qty:g}")
                if _cnt and len(detail) != _cnt:
                    log.err(f"明细行数不符：出库单 {_cnt} 行 vs 应收单 {len(detail)} 行"
                            f"（漏 {_cnt - len(detail)} 行）")
                    raise RuntimeError(
                        f"应收单明细行数不符：来源出库单 {_cnt} 行 vs 应收单 {len(detail)} 行 "
                        f"—— 勾选漏行，拒绝保存（金额对齐会把差额摊到别的行）")
                if _qty and _ar_qty and abs(_ar_qty - _qty) > 0.001:
                    log.err(f"数量合计不符：出库单 {_qty:g} vs 应收单 {_ar_qty:g}"
                            f"（差 {_ar_qty - _qty:+g}）")
                    raise RuntimeError(
                        f"应收单数量合计不符：来源出库单 {_qty:g} vs 应收单 {_ar_qty:g} "
                        f"（差 {_ar_qty - _qty:+g}）—— 拒绝保存")
        except RuntimeError:
            raise
        except Exception as _e:  # noqa: BLE001
            log.warn(f"金额核对服务端查询异常，本次跳过核对：{str(_e)[:120]}")

    # ---- 折扣分摊 ----
    if args.discount is not None:
        log.info(f"★ 折扣分摊：扣款 {args.discount:,.2f}，基数 {_money(base_amt)}")
        discs, info = ui.fill_discount_by_ratio(args.discount, kind="receivable")
        s = ui.detail_summary("receivable")
        log.info(f"分摊后合计：折扣 {_money(s['disc'])} / 不含税 {_money(s['notax'])}"
                 f" / 税额 {_money(s['tax'])} / 价税合计 {_money(s['all'])}")
        assert info["sum_after_fix"] == to_d(args.discount), "折扣合计没落到扣款值"

    # ---- 尾差对齐 ----
    tn = args.target_notax or None
    tt = args.target_tax or None
    ta = args.target_all or None
    if tn or tt or ta:
        log.info(f"★ 金额对齐：不含税→{tn or '(不校)'}  税额→{tt or '(不校)'}"
                 f"  价税合计→{ta or '(不校)'}")
        s = ui.detail_align_totals(target_notax=tn, target_tax=tt, target_all=ta,
                                   kind="receivable", max_gap="1.00")
        if not s["ok"]:
            shot(ui.page, SHOT_DIR, "align_not_ok", log)
            # ★★ 2026-10-03 修复（SF-01 变体）：以前这里只 warn 然后照样 save_bill()，
            #   实测浙江至优 AR105-202610-0007 折扣末两行没落库（少填 765.00），
            #   价税 96667.50 ≠ 目标 95902.50，4 轮对齐不达标却仍然保存 → 账静默做错。
            #   ⇒ 硬护栏：对齐不达标 = **停止，不保存**。宁可这一家失败挂起等人工，
            #     也绝不让带错金额的单据落库（下推专票/凭证都是基于它，错了会一路错下去）。
            #   2026-10-03 追加「价税合计」到报错里（三个数精确到分口径）。
            raise RuntimeError(
                f"金额对齐未达标，**已停止保存**（不允许带错金额落库）："
                f"不含税 {s['notax']:.2f} / 税额 {s['tax']:.2f}"
                f" / 价税 {s['all']:.2f}"
                f"  目标 不含税 {tn or '(不校)'} / 税额 {tt or '(不校)'}"
                f" / 价税 {ta or '(不校)'}"
                f"  —— 请检查折扣额是否逐行落库（detail_amounts 回读），人工复核后重跑")

    if args.dry_run:
        log.warn("--dry-run：不保存、不下推，到此为止")
        return None

    ui.save_bill()
    ui.page.wait_for_timeout(3000)
    ar_no = _read_no(ui, "FBillNo")
    if not ar_no:
        src = [str(r.get("FBILLNO") or "").strip() for r in (outstock_rows or [])]
        ar_no = _backfill_no(ui, "ar", since=_since_str(3),
                             customer=args.customer or None,
                             src_bills=[b for b in src if b] or None)
    log.ok(f"应收单已保存：{ar_no or '(单号未读到)'}")
    # ★ 2026-10-03（SF-55）：**服务端**回读业务日期。界面回显/日志都不算数，
    #   ExecuteBillQuery 才算数。不符就在推专票之前拦下，别让错误沿链扩散。
    verify_ar_biz_date(ui, ar_no, args.biz_date)
    # ★ 2026-10-31（SF-64）：逐行金额守恒回读 —— 差额被摊进**单价**时唯一还站得住的判据。
    #   摊进金额（当前路径）事后能用 Σ(数量×单价) 反查；摊进单价则单据内部完全自洽，
    #   只能与来源出库单勾稽。历史已有先例（AR-202608-0088 的 6 位小数反算单价）。
    verify_ar_line_amount(ui, ar_no, src_nos)
    shot(ui.page, SHOT_DIR, "pushchain_receivable", log)
    return ar_no


# ------------------------------------------------------------------
# 步骤 2：应收单下推专票（分录合并）
# ------------------------------------------------------------------
# 应收单明细三项金额（**原币**，FOR 后缀）。三项必须同源同币种才可比：
#   · 用明细 FOR 列逐行求和，不用单头 FNOTAXAMOUNT/FTaxAmount —— 单头可能记本位币，
#     外币单一比就错。
#   · 不合并 FAllAmountFor / FBillAllAmount（后者不存在，见 MEMORY 字段坑）。
AR_AMT_ENTRY_FIELDS = ("FNOTAXAMOUNTFOR_D", "FTAXAMOUNTFOR_D", "FALLAMOUNTFOR_D")
AMT_KEYS = ("notax", "tax", "all")
AMT_NAMES = {"notax": "不含税", "tax": "税额", "all": "价税合计"}


def _split_ars(ar_no):
    """`--ar-no` 支持单号，也支持逗号分隔的多张（多选合并下推一张票）。"""
    if isinstance(ar_no, (list, tuple)):
        return [str(x).strip() for x in ar_no if str(x).strip()]
    return [x.strip() for x in str(ar_no or "").split(",") if x.strip()]


def _ar_cond(ar_no, field="FBillNo"):
    ars = _split_ars(ar_no)
    if not ars:
        return ""
    if len(ars) == 1:
        return f"{field} = '{ars[0]}'"
    return f"{field} in (" + ",".join(f"'{a}'" for a in ars) + ")"


def _ar_amounts(kq, ar_no):
    """服务端读应收单明细三项金额（原币）→ ({'notax','tax','all'}, 明细行数)。

    支持 `--ar-no` 传多张（逗号分隔）：多张时**合计**，用于「同一单位多张应收单
    合并下推一张票」的三项精确校验。
    """
    cond = _ar_cond(ar_no)
    if not cond:
        return None, 0
    # ⚠️ 明细只放明细字段：混单头字段会被去重成单据头条数（SF-66）
    det = kq.rows("AR_receivable",
                  "FMaterialId.FNumber," + ",".join(AR_AMT_ENTRY_FIELDS),
                  cond, top=4000)
    if not det:
        return None, 0
    return {k: sum(to_d(r[f]) for r in det) for k, f in zip(AMT_KEYS, AR_AMT_ENTRY_FIELDS)}, len(det)


def _verify_invoice_vs_ar(ui, ar_no, detail, merge, log):
    """专票 ↔ 应收单 服务端反证（SF-69 / SF-72，2026-10-31 杭州 8 张漏行事故后补）。

    为什么必须做：专票下推后金蝶**不会**告诉你「少带了几行」——专票界面自己的
    明细合计是自洽的，批次 result.json 也照记 chain_ok=true。10/31 杭州账套就有
    8 张票各少 1~2 行整行物料（合计少开 69,836.75），当时只 warn 不拦 → 一路存到凭证。

    判据（**三项全部精确相等**，Decimal 量化到分，差 1 分也抛错、绝不保存）：
      ① 不含税：专票 Σ FNOTAXAMOUNT   ==  应收 Σ FNOTAXAMOUNTFOR_D
      ② 税　额：专票 Σ FDETAILTAXAMOUNT ==  应收 Σ FTAXAMOUNTFOR_D
      ③ 价税合计：专票 Σ FALLAMOUNT     ==  应收 Σ FALLAMOUNTFOR_D
      ④ 不合并（默认）时行数应 == 应收明细行数；不等只 warn
         （0 元/赠品行可能被金蝶过滤，金额已由 ①②③ 兜住）。

    ⚠️ 三项都卡，不能只卡价税合计：两条金额只要「不含税少 x、税额多 x」就能凑出
       相同的价税合计（税额算错时最常见），只比合计等于放过。
    ⚠️ 为什么是「完全相等」而不是「差 ≤ 0.01」：三项都是逐行原值搬运，不做税额分摊；
       实测杭州 10 月 83 张票额相符的单，价税合计差异**全部是 0.00**。
       写 `abs(diff) > 0.01` 等于「差正好 1 分就放行」，那是给漏行/错税额留后门。
    """
    from kdquery import KdQuery

    kq = KdQuery(ui.page)
    try:
        ar, n_det = _ar_amounts(kq, ar_no)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(
            f"专票反证失败：读不到应收单 {ar_no} 的服务端数据（{str(e)[:120]}）—— "
            f"无法证明专票没漏行，已停止（未保存）")
    if not ar:
        raise RuntimeError(f"专票反证失败：服务端查不到应收单 {ar_no} 的明细，已停止（未保存）")

    iv = {k: sum(r[k] for r in detail) for k in AMT_KEYS}
    log.info(f"[专票反证] 专票 {len(detail)} 行：不含税 {_money(iv['notax'])} / "
             f"税额 {_money(iv['tax'])} / 价税 {_money(iv['all'])}"
             f"  ←  应收 {ar_no} {n_det} 行：不含税 {_money(ar['notax'])} / "
             f"税额 {_money(ar['tax'])} / 价税 {_money(ar['all'])}")

    bad = [(k, iv[k], ar[k]) for k in AMT_KEYS if iv[k] != ar[k]]
    if bad:
        shot(ui.page, SHOT_DIR, "invoice_amt_mismatch", log)
        seg = "；".join(f"{AMT_NAMES[k]} 专票 {_money(a)} vs 应收 {_money(b)}"
                        f"（差 {_money(a - b)}）" for k, a, b in bad)
        raise RuntimeError(
            f"专票与应收单金额不符：{seg}。要求三项**完全相等**，差 1 分也不放行 —— "
            f"下推漏行 / 税额被重算（SF-69/SF-72）。已停止，**未保存**。"
            f"排查顺序：① 若为「分录合并」模式，改用 --no-invoice-merge 逐行继承再试"
            f"（合并后金蝶可能按汇总金额重算税额，差几分）；"
            f"② 若该单有折扣分摊，人工确认票面口径（明细含税合计会与单头天然不等）。")
    log.ok("专票 不含税 / 税额 / 价税合计 三项与应收单完全一致")

    if not merge and n_det and len(detail) != n_det:
        log.warn(f"专票 {len(detail)} 行 ≠ 应收明细 {n_det} 行（三项金额已完全对上，"
                 f"可能是 0 元/赠品行被过滤，请人工扫一眼）")


def _verify_invoice_saved(ui, inv_no, ar_no, log):
    """保存后**回读服务端**专票三项，再与应收单比一次（凡写必回读）。

    保存前比的是界面读数；金蝶在保存/提交时可能重算税额（尤其分录合并后），
    所以保存后必须用 IV_SALESIC 的真实落库值再验一遍 —— 这一步不过，绝不许去生成凭证。
    """
    from kdquery import KdQuery

    if not inv_no:
        raise RuntimeError("专票已保存但读不到单号，无法回读金额（不生成凭证）")
    kq = KdQuery(ui.page)
    try:
        rows = kq.rows("IV_SALESIC", "FBillNo,FNotaxAmount,FDETAILTAXAMOUNT,FAllAmount",
                       f"FBillNo = '{inv_no}'", top=5000)
        ar, _ = _ar_amounts(kq, ar_no)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"专票保存后回读失败（{str(e)[:120]}）—— 未生成凭证，请人工核对")
    if not rows:
        raise RuntimeError(f"专票保存后回读不到 {inv_no} 的明细 —— 未生成凭证")
    if not ar:
        raise RuntimeError(f"专票保存后回读不到应收单 {ar_no} 的明细 —— 未生成凭证")

    iv = {k: sum(to_d(r[f]) for r in rows)
          for k, f in zip(AMT_KEYS, ("FNotaxAmount", "FDETAILTAXAMOUNT", "FAllAmount"))}
    bad = [(k, iv[k], ar[k]) for k in AMT_KEYS if iv[k] != ar[k]]
    log.info(f"[保存后回读] {inv_no} {len(rows)} 行：不含税 {_money(iv['notax'])} / "
             f"税额 {_money(iv['tax'])} / 价税 {_money(iv['all'])}")
    if bad:
        seg = "；".join(f"{AMT_NAMES[k]} 专票 {_money(a)} vs 应收 {_money(b)}"
                        f"（差 {_money(a - b)}）" for k, a, b in bad)
        shot(ui.page, SHOT_DIR, "invoice_saved_mismatch", log)
        raise RuntimeError(
            f"专票 {inv_no} 落库后与应收单金额不符：{seg}。**专票已保存但金额不对**，"
            f"已停止，不生成凭证 —— 请作废该专票后重推（不要删凭证，也不要留着错票进账）。")
    log.ok(f"保存后回读：{inv_no} 三项与应收单 {ar_no} 完全一致")


_NETLOCK_JS = """() => {
  const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.display !== 'none'
           && s.visibility !== 'hidden' && s.opacity !== '0'; };
  const wins = Array.from(document.querySelectorAll('.k-window')).filter(vis);
  for (const w of wins) {
    const t = (w.innerText || '').replace(/\\s+/g, ' ').trim();
    if (t.indexOf('网控') < 0 && t.indexOf('网络控制') < 0 && t.indexOf('冲突') < 0) continue;
    const btns = Array.from(w.querySelectorAll('a,button,span')).filter(vis)
      .map(e => ({ txt: (e.innerText || '').trim(), r: e.getBoundingClientRect() }))
      .filter(b => ['继续', '取消', '确定'].indexOf(b.txt) >= 0)
      .map(b => ({ txt: b.txt, x: Math.round(b.r.x + b.r.width / 2),
                   y: Math.round(b.r.y + b.r.height / 2) }));
    return { text: t.slice(0, 400), btns };
  }
  return null;
}"""


def _netlock_conflict(ui):
    """下推后若弹「单据转换网控提示」→ 点取消并返回弹窗原文；没有则返回 None。

    ★ 绝不点「继续」：它会过滤掉被网控锁占住的单据，只转换剩余部分，
      界面不提示少了什么 —— 专票会静默缺行（SF-79）。
    """
    try:
        d = ui.page.evaluate(_NETLOCK_JS)
    except Exception:  # noqa: BLE001
        return None
    if not d:
        return None
    log.err(f"★ 下推被网控拦住：{d['text'][:200]}")
    for b in d.get("btns") or []:
        if b["txt"] == "取消":
            try:
                ui.page.mouse.click(b["x"], b["y"])
                ui.page.wait_for_timeout(1200)
            except Exception:  # noqa: BLE001
                pass
            break
    return d["text"]


def step_invoice(ui, args, ar_no):
    ars = _split_ars(ar_no)
    if not ars:
        raise RuntimeError("没有应收单号，无法下推专票（请用 --step receivable 先做，或 --ar-no 指定）")
    if len(ars) > 1:
        log.info(f"★ 多张应收单合并下推一张专票：{ars}（同一单位多张应收单 → 一张发票）")
        # ★ 合并的前提是**同一客户**：跨客户合并会把两个单位的票开成一张，直接停。
        try:
            from kdquery import KdQuery
            _rows = KdQuery(ui.page).rows("AR_receivable", "FBillNo,FCUSTOMERID.FName",
                                          _ar_cond(ars), top=500)
            _custs = sorted({str(r.get("FCUSTOMERID.FName")) for r in _rows})
            if len(_custs) != 1:
                raise RuntimeError(
                    f"多张应收单不属于同一客户：{_custs} —— 拒绝合并成一张发票。"
                    f"同一单位才能合并下推（--ar-no 用逗号分隔）。")
            log.ok(f"合并目标客户：{_custs[0]}（{len(ars)} 张应收单）")
        except RuntimeError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warn(f"客户一致性反查失败（{str(e)[:100]}）—— 继续，但下推后靠金额三项校验兜底")
    merge = bool(args.invoice_merge)      # 2026-11-01 起默认不合并，见 build_args 注释
    log.info(f"★ 下推专票转换规则 = {'分录合并（不推荐）' if merge else '分录不合并（逐行对应，不产生子单）'}")
    if merge:
        log.warn("分录合并会把同物料多行汇总：专票行数不再与应收单一一对应，"
                 "税额也可能被重算（三项精确校验可能拦下）。除非有明确理由，否则去掉 --invoice-merge。")
    # ★ 2026-10-03 修复：先把「应收单 - 新增」这类占单标签关掉再打开应收单列表。
    #   否则那张单的 `.kd-form-collapse-container` 会盖在功能搜索面板上面，
    #   点搜索结果时被拦成 `intercepts pointer events` 超时（SF-32 的变体）——
    #   实测 2026-10-03 首家就卡在这里，报：
    #     Locator.click: Timeout 6000ms / <div class="kd-form-collapse-container"> intercepts
    #   应收单此刻已保存并提交，标签留着也没用；销售出库单列表要保留（下一组起点）。
    closed = ui.close_all_tabs(keep_names=["销售出库单列表"], quiet=True)
    if closed:
        log.info(f"打开「应收单列表」前先关掉占单标签：{closed}")
        ui.page.wait_for_timeout(800)
    ui.open_receivable_list()
    # ★★ 2026-10-29（河南华洋事故）：**开页 ≠ 激活页**。
    #   若当前激活的还是「销售出库单列表」，后面的「按单号过滤 AR…」会作用在
    #   **出库单列表**上 → 0 行 → 后面报「找不到可见的列表网格」。
    #   这里显式确认激活页，不是就切过去，切不过去直接停。
    _cur = ui.active_tab() or ""
    if "应收单列表" not in _cur:
        log.warn(f"激活页不是应收单列表（当前 {_cur!r}）→ 强制切换")
        ui.activate_tab("应收单列表", timeout_ms=8000)
        ui.page.wait_for_timeout(1200)
        _cur = ui.active_tab() or ""
        if "应收单列表" not in _cur:
            raise RuntimeError(
                f"应收单列表未激活（当前 {_cur!r}），不能在错误页面上过滤/勾选，已停止")
    ui.clear_selection()
    # ★ 2026-10-27 修复：应收单列表是虚拟滚动（total 可能上千行、分页 200 行/页），
    #   --ar-no 复用的目标单号大概率不在第一页 → select_rows 扫不到会抛「找不到可见网格」。
    #   先按单据编号过滤成只这一张，让它排到第一页再勾。
    try:
        n_f = ui.set_bill_no_filter(ars, field="FBillNo", verify=True)
        log.info(f"按单号过滤 {ars} → 列表 {n_f} 行")
    except Exception as e:  # noqa: BLE001
        log.warn(f"按单号过滤失败（{str(e)[:100]}），退回直接勾选（可能翻不到页）")
    # ★ 应收单列表是**明细行列表**（一行 = 一条物料明细），不是一张单一行：
    #   2026-11-02 实测 0047(1 行)+0049(38 行) 过滤后列表 39 行。多选合并时必须把
    #   **所有明细行**都勾上，少一行就是少开一项货 —— 期望值取服务端明细行数。
    exp_rows = None
    try:
        from kdquery import KdQuery
        _det = KdQuery(ui.page).rows("AR_receivable", "FMaterialId.FNumber",
                                     _ar_cond(ars), top=4000)
        exp_rows = len(_det)
        log.info(f"服务端应收明细 {exp_rows} 行（过滤后列表应同此数）")
    except Exception as e:  # noqa: BLE001
        log.warn(f"服务端明细行数反查失败（{str(e)[:100]}）—— 只用界面命中数兜底")
    # strict=True：内部带「等遮罩 + 逐个回读 + 3 轮重试」，重试完仍少行就抛错（SF-70）
    n = ui.select_rows(ars, strict=True)
    real = ui.selected_count()
    log.info(f"应收单列表勾选 {ars} → 命中 {n} 行，真实选中 {real} 行")
    if exp_rows is not None and (real is None or real != exp_rows):
        shot(ui.page, SHOT_DIR, "select_multi_mismatch", log)
        msg = (f"勾选行数与服务端不符：{ars} 应有 {exp_rows} 行明细，列表命中 {n}、"
               f"真实选中 {real} —— 少勾的行不会进这张发票。")
        if len(ars) > 1:
            raise RuntimeError(msg + " 已停止（未下推）。")
        log.warn(msg + "（单张单继续，靠下推后的三项金额校验兜底）")
    # ★★ 2026-10-31 修正（SF-69）：这里勾的是**应收单列表**（一张单一行），
    #   旧代码却拿「应收单明细行数」当期望值 —— 口径根本不匹配：
    #     · 若服务端查询被去重成 1 行 → 期望 1、实际 1，护栏**空转**（10/31 杭州 8 张
    #       专票各漏 1~2 行整行物料，正是从这里溜过去的）；
    #     · 若真的返回明细行数 → 正常单也会被误拦。
    #   ⇒ 勾选阶段只卡「界面命中 n → 真实选中 real」；行级/金额校验挪到专票下推之后
    #     （_verify_invoice_vs_ar，那里才有票面明细和合计，能真正抓住漏行）。
    if real is None or real < n:
        shot(ui.page, SHOT_DIR, "select_truncated", log)
        raise RuntimeError(
            f"应收单 {ar_no} 勾选被截断：命中 {n} 行，真实选中 {real} 行 —— "
            f"虚拟滚动/分页导致漏勾，专票会少行错账。已停止，请人工核对后重试。")
    ui.push_to_invoice(merge=merge)
    # ★★★ 2026-11-02（SF-79）：下推后可能弹出「单据转换网控提示」——某张应收单被
    #   网控锁占着（上一次中断的转换没释放）。弹窗里「继续」会**静默丢掉被锁的单据**，
    #   只转换剩下的，界面上看不出少了什么。绝不能点继续，必须取消并明确报错。
    netlock = _netlock_conflict(ui)
    if netlock:
        shot(ui.page, SHOT_DIR, "netlock_conflict", log)
        raise RuntimeError(
            f"单据转换被网控锁拦住（不是勾选问题）：{netlock}\n"
            f"★ 不要点「继续」（会静默丢掉被锁的应收单，只推剩下的）。\n"
            f"解法：登录会话里残留的网控锁只能靠**重新登录**释放（登出→登录），"
            f"然后重跑本条命令。")
    if not ui.activate_tab("销售增值税专用发票 - 新增", timeout_ms=10000):
        raise RuntimeError("没等到专票标签，下推可能失败")
    ui.page.wait_for_timeout(2500)

    detail = ui.detail_amounts("invoice")
    tot = sum(r["all"] for r in detail)
    log.info(f"专票明细 {len(detail)} 行，价税合计 {_money(tot)}"
             f"（不含税 {_money(sum(r['notax'] for r in detail))}"
             f" / 税额 {_money(sum(r['tax'] for r in detail))}）")
    # ★★★ 2026-10-31（SF-69）：专票必须与「它自己的应收单」行数 + 价税合计双向对上，
    #   不符直接抛错（不保存）。旧逻辑只跟批次目标比不含税、且只 warn，挡不住漏行。
    _verify_invoice_vs_ar(ui, ar_no, detail, merge, log)
    if args.target_notax and abs(sum(r["notax"] for r in detail) - to_d(args.target_notax)) > to_d("0.05"):
        log.warn("专票不含税与目标差 > 0.05，检查应收单是否正确")
    else:
        log.ok("专票金额与目标一致（合并按物料汇总舍入，不合并逐行继承，应收单调平则专票天然对上）")
    if merge and len(detail) < 20:
        log.info(f"（分录合并生效：46 行应收 → {len(detail)} 行专票；"
                 f"若出现 -00000N 子单，改用 --no-invoice-merge）")

    ui.backfill_invoice_info(
        drawer=None, biz_date=args.biz_date or None,
        invoice_date=args.invoice_date or None,
        checker=args.checker or (CFG.get("rules", {}) or {}).get("invoice_checker"),
    )
    log.info("已回填 业务日期/发票日期/复核人（开票人保留系统默认，发票号不填）")

    if args.dry_run:
        log.warn("--dry-run：不保存、不提交，到此为止")
        return ""
    ui.save_bill()
    ui.page.wait_for_timeout(3000)
    inv_no = _read_no(ui, "FBillNo")
    if not inv_no:
        inv_no = _backfill_no(ui, "iv", since=_since_str(3))
    inv_no = _verify_iv_no(ui, inv_no, ar_no, expect_all=tot)   # ★ 服务端反证：读数必须能被来源应收单反查到
    log.ok(f"专票已保存：{inv_no or '(单号未读到)'}")
    # ★ 2026-11-01（SF-72）：保存前比的是界面读数，保存后必须回读服务端再比一次三项金额
    _verify_invoice_saved(ui, inv_no, ar_no, log)
    shot(ui.page, SHOT_DIR, "pushchain_invoice", log)
    return inv_no


# ------------------------------------------------------------------
# 步骤 3：生成凭证 + 清场
# ------------------------------------------------------------------
def step_voucher(ui, inv_no):
    # ★ 必须先关掉占着这张单据的标签，否则报「该业务单据正在被 XX 使用，本次不生成凭证」
    closed = ui.close_all_tabs(keep_names=["销售增值税专用发票列表", "销售出库单列表"], quiet=True)
    log.info(f"生成凭证前清占单标签：关掉 {closed}")
    # ★★ 2026-11-02（SF-75）：强摘（`kendomainTabControl.remove()`）只把 DOM 摘掉，
    #   服务端单据占用锁可能没释放 → 生成凭证会报「该业务单据正在被 XX 使用」。
    #   ★ 2026-11-02 二次修正：**不再提前硬抛**。实测浙江三阳 AR105-202610-0018，
    #     强摘的是「应收单 - 新增」，而凭证来源是**专票**，两者不是同一张单据
    #     → gy3_4_voucher 一次成功（转223）。反例 AR105-202610-0014 强摘的是专票「修改」页，
    #     锁就压在同一张专票上，才真的报占用。
    #   ⇒ 判据从「有没有强摘过」降级为「报告里有没有真报占用」：先真试一次（失败不产生脏数据），
    #     只有报告命中占用关键字才按 SF-75 抛错。避免让用户为一次未发生的冲突白重登。
    if ui.force_removed_bill_tabs:
        log.warn(f"★ 强摘过占单标签 {ui.force_removed_bill_tabs} —— 服务端锁可能未释放（SF-75），"
                 f"先真试一次生成凭证；若报告报「正在被 XX 使用」，需重登后再补（不要重推专票）")

    ui.open_invoice_list()
    # ★ 2026-10-29：同 step_invoice，开页 ≠ 激活页；在错误的列表上勾专票号会勾空。
    _cur = ui.active_tab() or ""
    if "销售增值税专用发票列表" not in _cur:
        log.warn(f"激活页不是专票列表（当前 {_cur!r}）→ 强制切换")
        ui.activate_tab("销售增值税专用发票列表", timeout_ms=8000)
        ui.page.wait_for_timeout(1200)
        _cur = ui.active_tab() or ""
        if "销售增值税专用发票列表" not in _cur:
            raise RuntimeError(f"专票列表未激活（当前 {_cur!r}），已停止（不在错误页面上勾单）")
    ui.clear_selection()
    if not inv_no:
        # ★ 不能退化到 select_all_rows()：专票列表里可能还有别的未审核/已审核单据，
        #   一旦全勾选就会给**所有**专票生成凭证（实测踩过界面读不到 FBILLNO 的情况）。
        #   宁可停下报错，也不要生成无关凭证。
        raise RuntimeError(
            "专票号读不到，拒绝在专票列表上「全选」生成凭证 —— "
            "请用 --step invoice 先保存专票，再用查询拿到单号后指定 --inv 生成，"
            "或改用 src/gy3_4_voucher.py --inv <专票号> --go")
    ui.select_rows([inv_no])
    log.info(f"勾选专票 {inv_no}")

    ui.generate_voucher()
    errs = ui.voucher_report_errors()
    if errs:
        for e in errs:
            log.err(f"凭证生成失败 {e.get('单据编号')} [{e.get('检查项')}] {e.get('提示信息')}")
        shot(ui.page, SHOT_DIR, "pushchain_voucher_error", log)
        # ★ SF-75：报告里真报「该业务单据正在被 XX 使用」= 服务端单据锁没释放，
        #   重试无效（实测等 >30 分钟也不放），唯一解法是重登；专票已审核，绝不重推。
        _busy = [e for e in errs if "使用" in str(e.get("提示信息") or "")]
        if _busy:
            raise RuntimeError(
                "生成凭证报「单据正在被使用」= 服务端单据占用锁未释放（SF-75）："
                f"{_busy[0].get('提示信息')} —— 请重新登录金蝶后再补："
                f"python src/gy3_4_voucher.py --inv {inv_no} --go，然后 write_digest.py 写摘要。"
                "**不要重推专票**（票已保存并审核，会推重）。")
        raise RuntimeError("凭证生成报告有错误，停止")
    log.ok("凭证生成报告 0 错误")


# ------------------------------------------------------------------
# dry-run：只读验算（不产生任何单据）
# ------------------------------------------------------------------
def dry_run_report(ui, args):
    """只读模式：打印筛选结果；若页面上正好开着「应收单 - 新增」，
    就顺手把折扣分摊与对齐方案算一遍给你看，**不写任何单元格、不保存**。"""
    tab = next((t for t in ui.tabs()
                if "应收单" in (t.get("text") or "") and "新增" in (t.get("text") or "")), None)
    if not tab:
        log.info("（当前没有打开的「应收单 - 新增」页，跳过分摊验算。）")
        log.info("  想看分摊结果：把一张应收单开在页面上再跑 --dry-run，"
                 "或直接不带 --dry-run 走正式流程。")
        return
    ui.activate_tab(tab["text"], timeout_ms=8000)
    ui.page.wait_for_timeout(2000)
    rows = ui.detail_amounts("receivable")
    if not rows:
        log.warn("应收单明细读不到行")
        return

    base = sum(r["all"] for r in rows)
    log.info(f"[验算] 应收单明细 {len(rows)} 行，价税合计 {_money(base)}")

    if args.discount is not None:
        from discount import allocate_by_amount
        discs, info = allocate_by_amount([r["all"] for r in rows], to_d(args.discount))
        log.info(f"[验算] 扣款 {info['want']:.2f}  逐行舍入合计 {info['sum_before_fix']:.2f}"
                 f"  尾差 {info['gap']:+.2f}"
                 + (f" → 补到最大行 seq={rows[info['anchor']]['seq']}" if info["anchor_fixed"] else ""))
        for i, (r, d) in enumerate(zip(rows, discs), 1):
            if i <= 5 or i == info["anchor"] + 1:
                log.info(f"   行{i} seq={r['seq']:>3} 含税={_money(r['all']):>12}"
                         f" 折扣={_money(d):>9}")

    if args.target_notax or args.target_tax:
        from discount import plan_alignment
        plan = plan_alignment(rows, target_notax=args.target_notax or None,
                              target_tax=args.target_tax or None)
        log.info(f"[验算] 当前 不含税 {_money(plan['cur']['notax'])}"
                 f" / 税额 {_money(plan['cur']['tax'])}"
                 f" / 价税合计 {_money(plan['cur']['all'])}")
        for k, label in (("notax", "不含税"), ("tax", "税额")):
            if k in plan["diff"]:
                log.info(f"[验算] {label} 差 {plan['diff'][k]:+.2f}"
                         f" → 锚点行 seq={plan['anchor_seq']} 建议改成 {_money(plan['suggest'][k])}")
        log.info(f"[验算] 是否需要校正：{plan['need_fix']}")
        log.info("       注：金蝶反算走单价会差 1~2 分，正式跑时以页面读数为准做闭环收敛。")
    log.warn("--dry-run：全程只读，没有下推、没有保存")


def _resolve_company(ui, ar_no, fallback=""):
    """摘要开头的单位全称：优先命令行，其次从应收单反查（只读查询，无副作用）。"""
    if fallback:
        return fallback.strip()
    try:
        from kdquery import KdQuery
        kq = KdQuery(ui.page)
        first = str(ar_no).split(",")[0].strip()
        rows = kq.rows("AR_receivable", "FBillNo,FCustomerID.FName",
                       f"FBillNo = '{first}'", top=20)
        if rows:
            return str(rows[0].get("FCustomerID.FName") or "").strip()
    except Exception as e:  # noqa: BLE001
        log.warn(f"[摘要] 反查客户名失败：{e}")
    return ""


def _run_digest(ui, ar_no, company, skip_detail=False):
    """调 write_digest.py 写摘要 + 改其他业务收入核算维度（子进程，与批量脚本同一条路）。"""
    wd = Path(__file__).resolve().parent / "write_digest.py"
    cmd = [sys.executable, str(wd), "--ar-no", ar_no, "--company", company, "--go"]
    if skip_detail:
        cmd.append("--skip-detail")
    log.info(f"[摘要] {' '.join(cmd)}")
    rc = subprocess.run(cmd, cwd=str(wd.parent.parent)).returncode
    if rc != 0:
        # 凭证已经生成了 —— 这里绝不能让人「重跑整条命令」，那会重复下推
        raise RuntimeError(
            f"摘要/核算维度写入失败（rc={rc}）。凭证已生成，**不要重跑本命令**；"
            f"修好后单独补：python src/write_digest.py --ar-no {ar_no} "
            f"--company {company} --go")
    if skip_detail:
        log.ok("[摘要] 摘要已写入并保存凭证（--skip-detail：6051.* 核算维度未动，留人工改）")
    else:
        log.ok("[摘要] 摘要 + 其他业务收入(6051.*)核算维度 已写入并保存凭证")


def run_invoice_stage(ui, args, ar_no, guard):
    """专票 → (可选)提交 → 凭证。--ar-no 复用已有应收单时也从这里进。"""
    inv_no = step_invoice(ui, args, ar_no)
    if args.step == "invoice":
        log.ok(f"按 --step invoice 停止（专票 {inv_no or '单号未读到'} 已保存，未提交）")
        return inv_no
    guard.check("submit", "提交专票（本组织实测：提交即审核）")
    ui.submit_bill()
    ui.page.wait_for_timeout(2500)
    log.ok("专票已提交（提交即审核）")

    guard.check("voucher", "生成总账凭证")
    step_voucher(ui, inv_no)

    # ★ 2026-11-02：可选一体跑 —— 凭证生成后立刻写摘要 + 改 6051.* 核算维度。
    #   为什么能接上：step_voucher 保留了「凭证生成报告列表」（瞬时单槽，只能由
    #   「生成凭证」弹出，搜不到、关了就再也打不开），write_digest 的入口正是它。
    if getattr(args, "with_digest", False):
        company = _resolve_company(ui, ar_no,
                                   getattr(args, "digest_company", "") or args.customer)
        if not company:
            raise RuntimeError("--with-digest 缺客户全称：请加 --customer 或 --digest-company")
        _run_digest(ui, ar_no, company, skip_detail=getattr(args, "skip_detail", False))
    return inv_no


def main():
    args = parse_args()
    if args.dry_run and args.yes:
        log.warn("--dry-run 与 --yes 同时给了：dry-run 优先，不会写任何东西")

    # ★ 折扣额口径（2026-10-03 用户定）：下推表里折扣给**负数**，但金蝶「折扣额」字段
    #   必须录**正数**（正=打折）。这里统一 abs，作为最底层兜底——即使运行器漏转负号，
    #   录进金蝶的也一定是正数，不会把「折扣」录成「加价」。
    if args.discount is not None and args.discount < 0:
        log.warn(f"--discount 收到负数 {args.discount}，按口径取绝对值（录金蝶为正数）")
        args.discount = abs(args.discount)

    t0 = time.time()

    def _tick(label):
        log.info(f"⏱ {label}：累计 {time.time() - t0:.1f}s")

    guard = Guard(CFG, log)
    if args.yes and not args.dry_run:
        for k in ("auto_submit", "auto_audit", "auto_voucher", "auto_voucher_save"):
            guard.s[k] = True
        log.warn("已用 --yes 放行全部不可逆动作（提交 / 审核 / 生成凭证）")

    with sync_playwright() as p:
        log.info(f"连接调试浏览器 {CFG['browser']['cdp_url']}")
        browser = p.chromium.connect_over_cdp(CFG["browser"]["cdp_url"])
        # ★ SF-85：pages[0] 可能是 Chrome「AI 模式」工具栏空壳页，必须按 URL 挑金蝶页
        try:
            page = pick_page(browser)
        except RuntimeError:
            raise SystemExit("调试浏览器里没有页面，请先跑「启动调试浏览器.bat」并登录金蝶")
        ui = KingdeeUI(page, CFG, log, guard)
        log.info(f"接管页面：{page.title()[:40]!r}")
        _tick("接管浏览器")

        ar_no = (args.ar_no or "").strip()
        if ar_no:
            log.info(f"★ --ar-no 复用已有应收单 {ar_no}：跳过筛选与建单")
        else:
            rows, sel = filter_outstock(ui, args)
            _tick("出库单筛选+勾选")

            if args.dry_run:
                dry_run_report(ui, args)
                browser.close()
                log.close()
                return 0

            # ---- 应收单（含折扣分摊 + 金额对齐）----
            ar_no = step_receivable(ui, args, rows)
            if args.step == "receivable":
                log.ok("按 --step receivable 停止（应收单已保存，未提交）")
                _tick("出库单→应收单")
                browser.close()
                log.close()
                return 0

            guard.check("submit", "提交应收单（本组织实测：保存即审核）")
            ui.submit_bill()
            ui.page.wait_for_timeout(2000)
            log.ok("应收单已提交（保存即审核）")
            _tick("出库单→应收单(含提交)")

        # ---- 专票 → 提交 → 凭证 + 清场 ----
        inv_no = run_invoice_stage(ui, args, ar_no, guard)
        _tick("应收单→专票→凭证")
        if not args.no_clean_tabs:
            closed = ui.close_all_tabs(keep_names=KEEP_TABS, quiet=True)
            if not any("销售出库单列表" in (t.get("text") or "") for t in ui.tabs()):
                ui.open_outstock_list()
            log.ok(f"清场：关掉 {closed} 个标签，剩下 {[t.get('text') for t in ui.tabs()]}")

        log.ok(f"全部结束：应收单 {ar_no or '-'} / 专票 {inv_no or '-'} / 总耗时 {time.time() - t0:.1f}s")
        browser.close()
    log.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except GuardError as e:
        log.err(f"护栏拦截：{e}")
        sys.exit(2)
