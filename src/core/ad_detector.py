"""三层规则广告分片识别"""

import re
from collections import Counter
from itertools import groupby

from src.models.segment import AdDetectionRule, M3U8Info, Segment


def detect_ads(info: M3U8Info, rule: AdDetectionRule | None = None) -> M3U8Info:
    """执行三层规则识别广告分片，直接在传入的 info 上标记"""
    if rule is None:
        rule = AdDetectionRule()

    _layer1_keyword(info, rule)
    _layer2_duration(info, rule)
    _layer3_discontinuity(info)

    return info


def _layer1_keyword(info: M3U8Info, rule: AdDetectionRule):
    """第一层：关键词匹配"""
    if not rule.keywords:
        return

    pattern = re.compile("|".join(re.escape(k) for k in rule.keywords), re.IGNORECASE)

    for seg in info.segments:
        if seg.is_ad:
            continue
        if pattern.search(seg.filename):
            seg.is_ad = True
            seg.ad_reason = "关键词命中"


def _layer2_duration(info: M3U8Info, rule: AdDetectionRule):
    """第二层：时长校验 —— 以 DISCONTINUITY 为天然边界，
    相邻断点之间的片段作为整体判断是否为广告块。
    无 DISCONTINUITY 时退化为滑动窗口扫描。"""
    if not rule.typical_durations:
        return

    tolerance = rule.duration_tolerance
    segments = info.segments
    n = len(segments)

    # 统计时长基线（取众数）
    dur_rounded = [round(s.duration) for s in segments]
    baseline_dur = Counter(dur_rounded).most_common(1)[0][0]

    def _is_anomalous(seg: Segment) -> bool:
        return abs(round(seg.duration) - baseline_dur) >= 2

    if info.discontinuity_positions:
        # 断点密度守卫：DISCONTINUITY 过密时，通常是视频库的分片管理标记
        # （如每 5 段一个断点），而非广告边界。此时基于断点的时长识别
        # 会大量误删正常片段，应跳过第二层。
        if len(info.discontinuity_positions) / n > 0.1:
            return

        # 以 DISCONTINUITY 为边界，逐块判断
        boundaries = sorted(info.discontinuity_positions)
        if boundaries[-1] < n:
            boundaries.append(n)

        # 预计算每个断点区间的块时长，用于判断短块的"孤立性"
        # （广告块是被长正片块包围的孤立短块；而某些视频库用密集断点
        #   管理分片，此时大量短块连续出现，并非广告）
        block_durations: list[float] = []
        for i in range(len(boundaries) - 1):
            bseg = segments[boundaries[i]:boundaries[i + 1]]
            block_durations.append(sum(s.duration for s in bseg) if bseg else 0.0)

        for i in range(len(boundaries) - 1):
            lo = boundaries[i]
            hi = boundaries[i + 1]
            block = segments[lo:hi]
            if len(block) < 1:
                continue

            block_dur = block_durations[i]
            hit_target = any(
                abs(block_dur - target) <= tolerance
                for target in rule.typical_durations
            )
            anomalous_count = sum(1 for s in block if _is_anomalous(s))
            is_anomalous_block = anomalous_count >= max(1, len(block) // 2)

            # 首块：仅当第一个断点位于视频开头（position 0）时才跳过，
            # 此时首块是正片开头；若第一个断点在中间，首块可能是广告，不能跳过
            is_head = (i == 0) and (boundaries[0] == 0) and len(info.discontinuity_positions) > 1
            # 尾块：最后一个断点之后的块，短块判断时排除，避免误判片尾
            is_tail_block = (i == len(boundaries) - 2)

            # 孤立性：短块需被"长块"（时长超过短块阈值）包围才可能是广告，
            # 否则视为密集断点下的正常分片
            prev_dur = None
            if i == 0 and boundaries[0] > 0:
                prev_dur = sum(s.duration for s in segments[:boundaries[0]])
            elif i > 0:
                prev_dur = block_durations[i - 1]
            next_dur = block_durations[i + 1] if i + 1 < len(block_durations) else None
            has_long_neighbor = (
                (prev_dur is not None and prev_dur > rule.short_block_max_duration)
                or (next_dur is not None and next_dur > rule.short_block_max_duration)
            )

            # 短块：被长正片块包围、时长很短的孤立中间块，多为中插广告
            is_short_block = (
                (not is_head) and (not is_tail_block)
                and (block_dur <= rule.short_block_max_duration)
                and has_long_neighbor
            )

            if is_head:
                continue

            should_flag = hit_target or is_anomalous_block or is_short_block

            if should_flag:
                for s in block:
                    if not s.is_ad:
                        s.is_ad = True
                        if hit_target:
                            s.ad_reason = f"时长校验 (DISCONTINUITY 间 {len(block)}段×{block_dur:.1f}s)"
                        elif is_anomalous_block:
                            s.ad_reason = f"DISCONTINUITY 间异常块 ({anomalous_count}/{len(block)}段异常)"
                        else:
                            s.ad_reason = f"DISCONTINUITY 间短块 ({len(block)}段×{block_dur:.1f}s)"
    else:
        # 无 DISCONTINUITY：滑动窗口扫描，要求半数以上分片异常
        for dur_target in sorted(rule.typical_durations):
            i = 0
            while i < n:
                total = 0.0
                j = i
                while j < n and total < dur_target + tolerance:
                    total += segments[j].duration
                    if abs(total - dur_target) <= tolerance:
                        group = segments[i : j + 1]
                        if len(group) >= 2 and not any(s.is_ad for s in group):
                            anomalous_count = sum(1 for s in group if _is_anomalous(s))
                            if anomalous_count >= len(group) // 2:
                                for s in group:
                                    s.is_ad = True
                                    s.ad_reason = f"时长校验 ({len(group)}段×{dur_target}s)"
                                i = j + 1
                                break
                    j += 1
                i += 1


def _layer3_discontinuity(info: M3U8Info):
    """第三层：DISCONTINUITY 边界锚定 ——
    广告块通常被 DISCONTINUITY 边界分隔，据此校验前两层标记的广告块边界
    是否与断点对齐，为识别结果补充锚定依据（仅标注，不改变标记结果）。"""
    if not info.discontinuity_positions:
        return

    boundaries = set(info.discontinuity_positions)
    n = len(info.segments)

    # 将连续广告片段分组为广告块
    blocks: list[list[Segment]] = []
    current: list[Segment] = []
    for seg in info.segments:
        if seg.is_ad:
            current.append(seg)
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)

    for block in blocks:
        start_idx = block[0].index
        end_idx = block[-1].index

        # 广告块起始应位于断点之后（或视频开头），结束应位于断点处（或视频末尾）
        anchored_start = (start_idx == 1) or ((start_idx - 1) in boundaries)
        anchored_end = (end_idx == n) or (end_idx in boundaries)

        note = "DISCONTINUITY 锚定" if (anchored_start and anchored_end) else "DISCONTINUITY 未对齐"
        for seg in block:
            if "DISCONTINUITY" not in seg.ad_reason:
                seg.ad_reason += f" + {note}"


def analyze_ads(info: M3U8Info) -> list[dict]:
    """分析广告分片，返回连续的广告段信息"""
    ad_segments = [s for s in info.segments if s.is_ad]
    if not ad_segments:
        return []

    groups = []
    for _, g in groupby(enumerate(ad_segments), lambda x: x[0] - x[1].index):
        group_items = list(g)
        segs = [item[1] for item in group_items]
        total_dur = sum(s.duration for s in segs)
        groups.append({
            "segments": segs,
            "count": len(segs),
            "duration": round(total_dur, 1),
            "start_index": segs[0].index,
            "end_index": segs[-1].index,
        })

    return groups