"""Unit and adversarial tests for multi-block vs. single-block overlap deduplication."""

from __future__ import annotations

from video_scribe.schemas.document_ir import (
    BatchRecognitionResult,
    BlockType,
    DocumentBlock,
    ProvenanceRef,
)
from video_scribe.schemas.pipeline import StitchDecisionKind
from video_scribe.schemas.video import MotionMode
from video_scribe.stitching.pipeline import DocumentStitcher


def _prov(fid: str, t0: float, t1: float) -> ProvenanceRef:
    return ProvenanceRef(frame_ids=[fid], timestamp_start=t0, timestamp_end=t1)


def test_many_left_paragraphs_vs_single_merged_right_with_new_tail() -> None:
    p1 = (
        "第二个实验使用 OpenAI GPT-5.6，展示先进模型如何借助 API 内置工具，"
        "在服务端形成 Deep Research 的编排闭环。GPT-5.6 的一个便利特性是自由格式工具调用"
        "（Freectorm Tool Calling），允许模型直接向工具发送原始文本。"
    )
    p2 = (
        "GPT-5.6 配合 Responses API 的网络搜索和代码解释器内置工具，"
        "能够自主搜索网络获取实时信息并编写代码进行深度分析，完成迭代研究过程。"
    )
    p3 = (
        "更重要的是，GPT-5.6 引入了意图澄清过程，在动手执行前先提出关键澄清问题，"
        "确保最终研究报告贴合用户真实需求。"
    )
    p4 = "需要说明的是，这个实验并不绑定某一家厂商，具备等价托管工具的提供商同样可以复现。"
    new_tail = "图 1-5 展示了原生工具调用的完整架构以及实际任务中的 ReAct 执行过程。"

    # Right batch merges mid-p1 + p2 + p3 + p4 + new_tail into one big paragraph
    merged_right = (
        "GPT-5.6 的一个便利特性是自由格式工具调用（Freeform Tool Calling），"
        "允许模型直接向工具发送原始文本。\n"
        f"{p2}\n{p3}\n{p4}\n{new_tail}"
    )

    b0 = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        frame_ids=["kf_0"],
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH, text=p1, provenance=_prov("kf_0", 0.0, 1.0)
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH, text=p2, provenance=_prov("kf_0", 0.0, 1.0)
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH, text=p3, provenance=_prov("kf_0", 0.0, 1.0)
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH, text=p4, provenance=_prov("kf_0", 0.0, 1.0)
            ),
        ],
    )
    b1 = BatchRecognitionResult(
        batch_id="b1",
        batch_index=1,
        frame_ids=["kf_1"],
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=merged_right,
                provenance=_prov("kf_1", 1.0, 2.0),
                redaction_uncertain=True,
            ),
        ],
    )

    doc, decisions = DocumentStitcher().stitch(
        [b0, b1], job_id="j_m2o", source_video="v.mp4", detected_mode=MotionMode.SCROLL
    )
    assert len(decisions) == 1
    assert decisions[0].kind == StitchDecisionKind.HEALED_SPLIT
    assert decisions[0].dropped_right_blocks == 1
    assert doc.healed_boundaries == 1
    assert len(doc.blocks) == 5
    full_text = "\n".join(b.text for b in doc.blocks)
    assert full_text.count("自由格式工具调用") == 1
    assert full_text.count("意图澄清过程") == 1
    assert full_text.count("并不绑定某一家厂商") == 1
    assert doc.blocks[-1].text == new_tail
    # Provenance and redaction_uncertain must propagate to matched left blocks
    assert "kf_1" in (doc.blocks[0].provenance.frame_ids if doc.blocks[0].provenance else [])
    assert doc.blocks[3].redaction_uncertain is True


def test_many_left_paragraphs_vs_single_right_mid_sentence_continuation() -> None:
    p1 = (
        "这里需要厘清一个常见的误解，关键在于分清两件事的归属。"
        "强化学习写进参数的是决策策略，工具执行则由框架基础设施完成，决策权交给了模型。"
    )
    p2_incomplete = (
        "Kimi K3 在 Agent 任务中的一个突出优势是长链工具调用的稳定性——"
        "它能够连续执行 200~300 次工具调用"
    )
    right_merged = (
        "误解，关键在于分清两件事的归属。强化学习写进参数的是决策策略，"
        "工具执行则由框架基础设施完成，决策权交给了模型^a。\n"
        f"{p2_incomplete}而保持思考的一致性，远超多数模型在数十次调用后就开始退化的表现。"
    )
    b0 = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        frame_ids=["kf_0"],
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH, text=p1, provenance=_prov("kf_0", 0.0, 1.0)
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=p2_incomplete,
                provenance=_prov("kf_0", 0.0, 1.0),
            ),
        ],
    )
    b1 = BatchRecognitionResult(
        batch_id="b1",
        batch_index=1,
        frame_ids=["kf_1"],
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=right_merged,
                provenance=_prov("kf_1", 1.0, 2.0),
            )
        ],
    )

    doc, decisions = DocumentStitcher().stitch(
        [b0, b1], job_id="j_m2o_mid", source_video="v.mp4", detected_mode=MotionMode.SCROLL
    )
    assert decisions[0].kind == StitchDecisionKind.HEALED_SPLIT
    assert len(doc.blocks) == 2
    assert doc.blocks[0].text == p1
    assert "200~300 次工具调用而保持思考的一致性" in doc.blocks[1].text
    assert "\n".join(b.text for b in doc.blocks).count("关键在于分清两件事的归属") == 1


def test_many_left_paragraphs_fully_redundant_single_right_dropped() -> None:
    p1 = "第一段说明系统在流式采集阶段严格保持恒定内存占用，不会将整段长视频一次性读入内存。"
    p2 = "第二段说明批次识别结果通过 SQLite 事务原子落盘，任意时刻中断重启均可零重复续跑。"
    b0 = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        blocks=[
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p1),
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p2),
        ],
    )
    b1 = BatchRecognitionResult(
        batch_id="b1",
        batch_index=1,
        blocks=[DocumentBlock(block_type=BlockType.PARAGRAPH, text=f"{p1}\n{p2}")],
    )
    doc, decisions = DocumentStitcher().stitch([b0, b1], job_id="j_red", source_video="v.mp4")
    assert decisions[0].kind == StitchDecisionKind.HEALED_SPLIT
    assert len(doc.blocks) == 2


def test_one_left_merged_block_vs_many_structured_right_blocks() -> None:
    prefix = "Kimi K3 面向长周期编程与 Agent 工作负载优化，在开源模型中表现突出。"
    heading = "实验 1-3 ★：GPT-5.6 原生 Deep Research 能力"
    p1 = (
        "第二个实验使用 OpenAI GPT-5.6，展示先进模型如何借助 API 内置工具，"
        "在服务端形成搜索与分析的编排闭环，省去繁琐的 JSON 转义步骤。"
    )
    p2_head = "GPT-5.6 配合 Responses API 的网络搜索和代码解释器内置工具，能够自主完成迭代研究"
    p2_full = p2_head + "过程，并针对东盟十国首都距离等复杂问题编写 Python 脚本进行计算。"
    p3 = "此外，系统还会先发起意图澄清对话以确认用户偏好的数据源和指标。"

    b0 = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        frame_ids=["kf_0"],
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=f"{prefix}\n{heading}\n{p1}\n{p2_head}",
                provenance=_prov("kf_0", 0.0, 1.0),
            )
        ],
    )
    b1 = BatchRecognitionResult(
        batch_id="b1",
        batch_index=1,
        frame_ids=["kf_1"],
        blocks=[
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=1,
                text="实验 1-3 *：GPT-5.6 原生 Deep Research 能力",
                provenance=_prov("kf_1", 1.0, 2.0),
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH, text=p1, provenance=_prov("kf_1", 1.0, 2.0)
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH, text=p2_full, provenance=_prov("kf_1", 1.0, 2.0)
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH, text=p3, provenance=_prov("kf_1", 1.0, 2.0)
            ),
        ],
    )

    doc, decisions = DocumentStitcher().stitch(
        [b0, b1], job_id="j_o2m", source_video="v.mp4", detected_mode=MotionMode.SCROLL
    )
    assert decisions[0].kind == StitchDecisionKind.HEALED_SPLIT
    assert decisions[0].dropped_right_blocks == 3
    assert doc.healed_boundaries == 1
    assert len(doc.blocks) == 5
    assert doc.blocks[0].text == prefix
    assert doc.blocks[1].block_type == BlockType.HEADING
    assert "实验 1-3" in doc.blocks[1].text
    full_text = "\n".join(b.text for b in doc.blocks)
    assert full_text.count("第二个实验使用 OpenAI GPT-5.6") == 1
    assert full_text.count("迭代研究过程") == 1
    assert p3 in full_text


def test_numeric_guard_blocks_multi_block_merge_on_distinct_step_or_param_numbers() -> None:
    # Many-to-one with distinct step numbers must NEVER merge
    b0 = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=(
                    "Step 1: Initialize the database connection pool and validate "
                    "schema migrations with lr=0.001."
                ),
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=(
                    "Step 2: Run the batch ingestion worker with batch_size=32 "
                    "and verify checkpoints."
                ),
            ),
        ],
    )
    b1 = BatchRecognitionResult(
        batch_id="b1",
        batch_index=1,
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=(
                    "Step 3: Initialize the database connection pool and validate "
                    "schema migrations with lr=0.002.\n"
                    "Step 4: Run the batch ingestion worker with batch_size=64 and "
                    "verify checkpoints."
                ),
            )
        ],
    )
    doc, decisions = DocumentStitcher().stitch([b0, b1], job_id="j_num_m2o", source_video="v.mp4")
    assert decisions[0].kind == StitchDecisionKind.NO_OVERLAP
    assert len(doc.blocks) == 3

    # One-to-many with distinct experiment numbers must NEVER merge
    b2 = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=(
                    "实验 1-2：模型原生工具调用测试。\n"
                    "本实验评估模型在多轮复杂任务中自动规划工具调用并汇总最终结果的能力。"
                ),
            )
        ],
    )
    b3 = BatchRecognitionResult(
        batch_id="b1",
        batch_index=1,
        blocks=[
            DocumentBlock(
                block_type=BlockType.HEADING,
                heading_level=1,
                text="实验 1-3：模型原生工具调用测试。",
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text="本实验评估模型在多轮复杂任务中自动规划工具调用并汇总最终结果的能力。",
            ),
        ],
    )
    doc2, decisions2 = DocumentStitcher().stitch([b2, b3], job_id="j_num_o2m", source_video="v.mp4")
    assert decisions2[0].kind == StitchDecisionKind.NO_OVERLAP
    assert len(doc2.blocks) == 3


def test_interior_match_and_non_prose_barrier_never_false_merge() -> None:
    p1 = "第一段详细阐述了滚动录屏相位相关追踪算法如何在恒定内存下精确测量纵向位移。"
    p2 = "第二段进一步解释了自适应重叠带采样如何避免回滚重看导致的内容重复输出。"
    p3 = "第三段转向讨论完全不同的离线浏览器渲染流程以及矢量图降级安全策略。"

    # Right repeats p1+p2 (interior of left, NOT suffix reaching end of p3) -> MUST NOT merge
    b0 = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        blocks=[
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p1),
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p2),
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p3),
        ],
    )
    b1 = BatchRecognitionResult(
        batch_id="b1",
        batch_index=1,
        blocks=[DocumentBlock(block_type=BlockType.PARAGRAPH, text=f"{p1}\n{p2}")],
    )
    doc_int, dec_int = DocumentStitcher().stitch([b0, b1], job_id="j_int_m", source_video="v.mp4")
    assert dec_int[0].kind == StitchDecisionKind.NO_OVERLAP
    assert len(doc_int.blocks) == 4

    # Non-prose CODE barrier between p1 and p2 prevents multi-block window crossing over CODE
    b2 = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        blocks=[
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p1),
            DocumentBlock(block_type=BlockType.CODE, code_language="python", text="print('hi')"),
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=p2),
        ],
    )
    b3 = BatchRecognitionResult(
        batch_id="b1",
        batch_index=1,
        blocks=[DocumentBlock(block_type=BlockType.PARAGRAPH, text=f"{p1}\n{p2}")],
    )
    doc_bar, dec_bar = DocumentStitcher().stitch([b2, b3], job_id="j_bar", source_video="v.mp4")
    assert dec_bar[0].kind == StitchDecisionKind.NO_OVERLAP
    assert len(doc_bar.blocks) == 4


def test_unicode_casefold_expansion_multi_block_offset_safety() -> None:
    # ß -> ss, ﬁ -> fi, ﬂ -> fl right at the overlap seam boundaries
    u1 = "Große Maßnahmen für ﬁnale Prüfungen und Straße-Veriﬁkation bleiben vollständig stabil."
    u2 = (
        "Die anschließende Ofﬂine-Auswertung überprüft sämtliche Ergebnisse mit höchster Präzisionß"
    )
    tail = " und erstellt einen Abschlussbericht."

    b0 = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        blocks=[
            DocumentBlock(block_type=BlockType.PARAGRAPH, text="Vorwort: " + u1),
            DocumentBlock(block_type=BlockType.PARAGRAPH, text=u2),
        ],
    )
    b1 = BatchRecognitionResult(
        batch_id="b1",
        batch_index=1,
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=f"{u1}\n{u2}{tail}",
            )
        ],
    )
    doc, decisions = DocumentStitcher().stitch([b0, b1], job_id="j_uni_m", source_video="v.mp4")
    assert decisions[0].kind == StitchDecisionKind.HEALED_SPLIT
    assert len(doc.blocks) == 2
    assert "Abschlussbericht." in doc.blocks[1].text
    assert "\n".join(b.text for b in doc.blocks).count("Maßnahmen") == 1


def test_one_left_to_many_right_mid_sentence_keeps_left_intact_and_trims_right() -> None:
    mid_intro = "前面还有半句未结束的说明然后紧接着"
    p1 = "强化学习写进参数的是工具调用的决策策略，工具本身及其沙盒执行环境则由服务端基础设施负责。"
    p2_head = "因此编排循环并没有消失，而是从客户端迁移到了服务端并且能够持续运行"
    p2_tail = "数百步而不退化，显著提升长链任务成功率。"
    p3 = "后续章节将进一步比较不同厂商的托管工具协议。"

    b0 = BatchRecognitionResult(
        batch_id="b0",
        batch_index=0,
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=f"{mid_intro}{p1}\n{p2_head}",
                provenance=_prov("kf_0", 0.0, 1.0),
            )
        ],
    )
    b1 = BatchRecognitionResult(
        batch_id="b1",
        batch_index=1,
        blocks=[
            DocumentBlock(
                block_type=BlockType.PARAGRAPH, text=p1, provenance=_prov("kf_1", 1.0, 2.0)
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH,
                text=p2_head + p2_tail,
                provenance=_prov("kf_1", 1.0, 2.0),
            ),
            DocumentBlock(
                block_type=BlockType.PARAGRAPH, text=p3, provenance=_prov("kf_1", 1.0, 2.0)
            ),
        ],
    )
    doc, decisions = DocumentStitcher().stitch([b0, b1], job_id="j_o2m_mid", source_video="v.mp4")
    assert decisions[0].kind == StitchDecisionKind.HEALED_SPLIT
    assert len(doc.blocks) == 2
    assert mid_intro in doc.blocks[0].text
    assert p2_head + p2_tail in doc.blocks[0].text
    assert doc.blocks[0].text.count("决策策略") == 1
    assert doc.blocks[1].text == p3
