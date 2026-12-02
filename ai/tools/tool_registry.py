from ai.tools.create_goal import CreateGoalTool
from ai.tools.create_transaction import CreateTransactionTool
from ai.tools.get_period_summary import GetPeriodSummaryTool

TOOLS = {
    "create_transaction": CreateTransactionTool,
    "create_goal": CreateGoalTool,
    "get_period_summary": GetPeriodSummaryTool,
}
