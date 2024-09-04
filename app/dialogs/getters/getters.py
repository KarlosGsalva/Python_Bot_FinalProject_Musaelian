from aiogram_dialog import DialogManager


async def get_user_name(dialog_manager: DialogManager, **kwargs):
    user = dialog_manager.event.from_user
    username = user.username or user.full_name
    return {"name": username}

