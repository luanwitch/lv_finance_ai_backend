from goals.models import Goal


class CreateGoalTool:

    @staticmethod
    def execute(user, data):

        title = (data.get("title") or data.get("name") or "").strip()
        target_amount = data.get("target_amount")
        deadline = data.get("deadline") or None
        description = (data.get("description") or "Criada pelo LV Finance IA").strip()

        if not title:
            raise ValueError("Título da meta é obrigatório.")

        # Verifica se a meta já existe
        goal = Goal.objects.filter(
            user=user,
            title=title,
            status="active"
        ).first()

        if goal:
            return {
                "message": "Você já possui essa meta cadastrada.",
                "goal_id": goal.id
            }

        # Cria nova meta
        goal = Goal.objects.create(
            user=user,
            title=title,
            description=description,
            target_amount=target_amount,
            current_amount=data.get("current_amount") or 0,
            deadline=deadline,
            status="active"
        )

        return {
            "message": "Meta criada com sucesso",
            "goal_id": goal.id
        }