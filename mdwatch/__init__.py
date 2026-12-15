"""mdwatch —— 通过 SSH 实时监控远程 MD 任务。

模块划分：
    ssh          ~/.ssh/config 解析 + 常驻连接池（帧协议）
    remote       远端采集脚本生成（进程/GPU/top/日志摘要）与输出解析
    snapshot     把一次采集结果组装成 HostSnapshot / TaskView
    procclass    进程角色判定（engine / wrapper / other）与去重规则
    logprogress  GROMACS / AMBER 日志进度解析、日志优先级打分
    monitor      并行采集、GPU 异步缓存、速度 / ETA / 停滞判定
    render       rich 渲染（含紧凑布局）
    window       固定「标题 + 视口 + 状态栏」的全屏框架，支持滚动与自动降级
    watch        主循环（后台采集 + 固定节奏重绘 + 键盘）
    cli          命令行入口
"""

__version__ = "0.1.0"