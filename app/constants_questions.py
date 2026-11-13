"""AI 问答快捷问题与学术搜索热门词题库。

按研究方向分类，用于动态推荐：
- AI 问答页面：随机抽 4 个快捷问题
- 学术搜索页面：随机抽 6 个热门搜索词
"""

# AI 问答快捷问题池（每个方向 10 题，前端随机抽 4 题展示）
QUICK_QUESTIONS: dict[str, list[tuple[str, str, str]]] = {
    # (问题文本, 卡片标题, 卡片描述)
    "object_detection": [
        ("YOLO 系列目标检测算法的发展历程是怎样的？", "YOLO 发展历程", "了解 YOLO 从 v1 到 v11 的演进"),
        ("DETR 和 DINO 的核心创新是什么？", "Transformer 检测器", "基于 Transformer 的端到端检测"),
        ("目标检测中 Anchor-based 和 Anchor-free 方法有什么区别？", "Anchor 机制对比", "有锚框 vs 无锚框方法的优劣"),
        ("两阶段和单阶段目标检测器的优缺点对比", "检测器架构对比", "Faster R-CNN vs YOLO 等方法"),
        ("NMS 在目标检测中的作用是什么？有哪些改进方法？", "NMS 后处理", "非极大值抑制与 Soft-NMS / DIoU-NMS"),
        ("FPN 和 PANet 在多尺度特征融合中的创新", "特征金字塔网络", "自底向上与自顶向下的特征融合"),
        ("小目标检测有哪些有效的技巧和方法？", "小目标检测", "针对小物体的数据增强与网络设计"),
        ("目标检测中的数据增强方法有哪些？", "数据增强技巧", "Mosaic / Mixup / CutOut 等增强策略"),
        ("实时目标检测模型如何在精度和速度间平衡？", "实时检测优化", "轻量化网络与模型压缩技术"),
        ("注意力机制在目标检测中的应用效果如何？", "注意力机制", "CBAM / SE / SA 等注意力模块"),
    ],
    "medical_segmentation": [
        ("U-Net 在医学图像分割中为什么这么流行？", "U-Net 架构", "编码器-解码器与跳跃连接"),
        ("nnU-Net 的自适应配置是如何实现的？", "nnU-Net 自动化", "自动调参与数据集自适应"),
        ("Transformer 在医学分割中有哪些应用？", "Transformer 分割", "Swin-Unet / TransUNet 等架构"),
        ("3D 医学图像分割相比 2D 有哪些优势和挑战？", "2D vs 3D 分割", "体素级分割的内存与计算开销"),
        ("少样本场景下的医学图像分割方法有哪些？", "少样本分割", "Few-shot / Meta-learning 策略"),
        ("医学图像分割中的损失函数选择有什么讲究？", "分割损失函数", "Dice Loss / Focal Loss / Boundary Loss"),
        ("多模态医学图像融合分割的最新进展", "多模态融合", "CT + MRI / PET-CT 联合分割"),
        ("医学分割模型的泛化能力如何提升？", "模型泛化", "域适应与迁移学习方法"),
        ("实例分割和语义分割在医学影像中的应用场景", "分割任务类型", "器官分割 vs 病灶检测"),
        ("弱监督和半监督方法在医学分割中的应用", "弱监督分割", "减少标注成本的训练策略"),
    ],
    "traditional_clustering": [
        ("K-means 和层次聚类的区别与适用场景", "经典聚类方法", "划分式 vs 层次式聚类"),
        ("如何选择合适的聚类数量？", "聚类数选择", "肘部法则 / 轮廓系数 / Gap 统计量"),
        ("DBSCAN 和 OPTICS 在密度聚类中的优势", "密度聚类", "基于密度的噪声过滤与任意形状簇"),
        ("高维数据聚类有哪些有效方法？", "高维聚类", "降维 + 聚类 / 子空间聚类"),
        ("聚类效果评价指标有哪些？如何选择？", "聚类评估", "轮廓系数 / DB Index / CH Index"),
        ("谱聚类的原理和应用场景是什么？", "谱聚类", "图论与特征值分解"),
        ("如何处理聚类中的离群点和噪声？", "离群点检测", "LOF / Isolation Forest 等方法"),
        ("混合高斯模型在聚类中的应用", "GMM 聚类", "概率生成模型与 EM 算法"),
        ("时间序列数据的聚类方法有哪些？", "时序聚类", "DTW / Shape-based 聚类"),
        ("聚类结果的稳定性和可重复性如何保证？", "聚类稳定性", "多次初始化与一致性检验"),
    ],
    "deep_clustering": [
        ("深度聚类和传统聚类的核心区别是什么？", "深度聚类原理", "表征学习 + 聚类联合优化"),
        ("DEC（Deep Embedded Clustering）的训练流程", "DEC 算法", "自编码器预训练 + KL 散度优化"),
        ("对比学习在深度聚类中的应用", "对比学习聚类", "SimCLR / MoCo 与聚类结合"),
        ("如何解决深度聚类的簇不平衡问题？", "簇平衡", "伪标签重平衡与损失函数设计"),
        ("图神经网络在聚类中的应用效果", "GNN 聚类", "基于图结构的深度聚类"),
        ("深度聚类的评估指标和可视化方法", "聚类评估", "NMI / ARI / t-SNE 可视化"),
        ("自监督学习如何提升聚类性能？", "自监督聚类", "无标签预训练与聚类微调"),
        ("深度聚类在图像分割中的应用", "无监督分割", "像素级聚类与语义发现"),
        ("端到端深度聚类框架有哪些？", "端到端架构", "JULE / IIC / DeepCluster 等方法"),
        ("深度聚类的过拟合问题如何缓解？", "正则化策略", "Dropout / 数据增强 / 早停"),
    ],
    "embodied_intelligence": [
        ("具身智能和传统机器人学的核心区别是什么？", "具身 vs 传统机器人", "感知-决策-执行闭环与环境交互"),
        ("大语言模型如何增强机器人的任务规划能力？", "LLM 任务规划", "GPT / LLaMA 驱动的高层规划"),
        ("VLA（视觉-语言-行动）模型的最新进展", "VLA 模型", "RT-2 / OpenVLA / π0 等架构"),
        ("具身智能中的模仿学习方法有哪些？", "模仿学习", "BC / IRL / DAgger 等策略"),
        ("强化学习在机器人操作任务中的应用", "RL 机器人操作", "稀疏奖励 / Sim-to-Real 迁移"),
        ("多模态感知在具身智能中的作用是什么？", "多模态感知", "视觉 + 触觉 + 语音融合"),
        ("世界模型（World Model）怎样帮助具身智能体规划？", "世界模型", "Dreamer / JEPA 等预测模型"),
        ("Sim-to-Real 迁移有哪些主要挑战和解决方案？", "Sim-to-Real", "域随机化 / 真实数据微调"),
        ("如何评估具身智能体在操作任务中的表现？", "性能评估", "成功率 / 泛化性 / 任务复杂度"),
        ("具身智能的 Foundation Model 路线与模块化路线对比", "技术路线对比", "端到端 vs 模块化设计取舍"),
    ],
    "general": [
        ("帮我精读一篇文献并生成要点卡", "精读卡", "问题/方法/数据/结论/局限六块拆解"),
        ("对比这几篇文献的方法与结论", "文献对比", "多篇横向对比，产出对比表"),
        ("把这篇文献做成组会汇报 PPT", "组会 PPT", "自动生成可下载的演示文稿"),
        ("这个主题最近有什么新进展？", "主题综述", "多源检索并带引用总结"),
        ("核验我列出的参考文献是否真实", "引用核验", "逐条核对 DOI 与标题一致性"),
        ("根据这份数据生成图表", "数据图表", "沙箱执行代码出图并给结论"),
        ("把这些要点整理成结构化笔记", "笔记沉淀", "归档进个人知识库"),
        ("我的研究可以从哪里切入？", "选题建议", "基于你的文献库给方向建议"),
    ],
}

# 学术搜索热门词池（每个方向 8 个，前端随机抽 6 个展示）
HOT_SEARCHES: dict[str, list[tuple[str, str]]] = {
    # (搜索词, 显示文本)
    "object_detection": [
        ("YOLO", "YOLO"),
        ("DETR transformer detection", "DETR"),
        ("Faster R-CNN", "Faster R-CNN"),
        ("feature pyramid network", "FPN"),
        ("anchor-free detection", "Anchor-free"),
        ("real-time object detection", "实时检测"),
        ("small object detection", "小目标检测"),
        ("attention mechanism detection", "注意力机制"),
    ],
    "medical_segmentation": [
        ("U-Net medical segmentation", "U-Net"),
        ("nnU-Net", "nnU-Net"),
        ("TransUNet transformer", "TransUNet"),
        ("3D medical image segmentation", "3D 分割"),
        ("few-shot medical segmentation", "少样本分割"),
        ("multi-modal medical image", "多模态融合"),
        ("weakly supervised segmentation", "弱监督分割"),
        ("organ segmentation", "器官分割"),
    ],
    "traditional_clustering": [
        ("K-means clustering", "K-means"),
        ("DBSCAN density clustering", "DBSCAN"),
        ("hierarchical clustering", "层次聚类"),
        ("spectral clustering", "谱聚类"),
        ("clustering validation index", "聚类评估"),
        ("high-dimensional clustering", "高维聚类"),
        ("outlier detection", "离群点检测"),
        ("time series clustering", "时序聚类"),
    ],
    "deep_clustering": [
        ("deep embedded clustering DEC", "DEC"),
        ("contrastive learning clustering", "对比学习聚类"),
        ("self-supervised clustering", "自监督聚类"),
        ("graph neural network clustering", "GNN 聚类"),
        ("end-to-end deep clustering", "端到端聚类"),
        ("unsupervised image segmentation", "无监督分割"),
        ("deep clustering evaluation", "深度聚类评估"),
        ("clustering with neural networks", "神经网络聚类"),
    ],
    "embodied_intelligence": [
        ("vision-language-action model", "VLA 模型"),
        ("robot learning manipulation", "机器人操作"),
        ("embodied AI navigation", "具身导航"),
        ("imitation learning robot", "模仿学习"),
        ("sim-to-real transfer", "Sim-to-Real"),
        ("diffusion policy robot", "Diffusion Policy"),
        ("reinforcement learning robotics", "机器人强化学习"),
        ("world model embodied agent", "世界模型"),
    ],
    "general": [
        ("deep learning survey", "最新综述"),
        ("transformer applications", "Transformer 应用"),
        ("benchmark and evaluation", "基准与评测"),
        ("dataset and annotation", "数据集与标注"),
        ("open source implementation", "开源实现"),
        ("research trends", "研究趋势"),
    ],
}


def get_random_quick_questions(direction: str, count: int = 4) -> list[dict[str, str]]:
    """随机抽取快捷问题。

    Args:
        direction: 研究方向
        count: 抽取数量

    Returns:
        包含 question / title / desc 的字典列表
    """
    import random

    pool = QUICK_QUESTIONS.get(direction, QUICK_QUESTIONS["general"])
    selected = random.sample(pool, min(count, len(pool)))
    return [
        {"question": q, "title": title, "desc": desc}
        for q, title, desc in selected
    ]


def get_random_hot_searches(direction: str, count: int = 6) -> list[dict[str, str]]:
    """随机抽取热门搜索词。

    Args:
        direction: 研究方向
        count: 抽取数量

    Returns:
        包含 query / label 的字典列表
    """
    import random

    pool = HOT_SEARCHES.get(direction, HOT_SEARCHES["general"])
    selected = random.sample(pool, min(count, len(pool)))
    return [{"query": q, "label": label} for q, label in selected]
