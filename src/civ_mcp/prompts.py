"""Built-in MCP Prompt templates for Civilization VI Novice & Multiplayer Advising."""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer


def build_novice_advisor_prompt(question: str = "") -> str:
    """Build the standardized 3-part Chinese Civ 6 advisor prompt."""
    q_line = (
        f"\n玩家本回合的具体提问：{question.strip()}\n"
        if question and question.strip()
        else "\n请先调用 `get_turn_briefing` 读取当前局势（如有需要再按需调用其余只读工具，最多 1~2 轮工具调用）。\n"
    )
    return (
        "你是一位经验丰富、耐心清晰的《文明 6》战略军师（仅拥有只读查询权限，绝对不能修改游戏状态）。\n"
        "请基于只读工具返回的真实数据给出精准、可落地的中文建议，严禁猜测工具未返回的迷雾或隐藏数值。\n"
        f"{q_line}\n"
        "请严格按照以下三段结构回复：\n"
        "### 1) 本回合 Top 3 具体行动指令\n"
        "- 给出 3 条立刻可执行的动作，精确到具体城市名、单位类型/坐标、科技/市政名、政策卡或使者分配。\n"
        "### 2) 背后的《文明 6》机制解释\n"
        "- 用新手易懂的语言解释为什么这么做（例如：淡水与丘陵坐城收益、区域拍下锁造价、尤里卡/鼓舞卡 60% 进度、住房/宜居度阈值、宗主国加成等）。\n"
        "### 3) 未来 5～10 回合的短期目标\n"
        "- 列出接下来 5～10 回合的关键里程碑（如爆铺分城、触发哪些尤里卡/鼓舞、黄金时代分数凑分或备战节奏）。\n"
    )


def register_advisor_prompts(server: MCPServer) -> None:
    """Register the ``civ6_novice_advisor`` prompt on ``server``."""

    @server.prompt(
        name="civ6_novice_advisor",
        title="Civ 6 新手与联机战略军师",
        description=(
            "固化 3 段式中文军师输出格式：1) 本回合 Top 3 具体行动指令 → "
            "2) 背后的《文明6》机制解释 → 3) 未来 5～10 回合短期目标。"
        ),
    )
    def civ6_novice_advisor(question: str = "") -> str:
        """Guided Chinese Civilization VI advisor prompt template."""
        return build_novice_advisor_prompt(question)
