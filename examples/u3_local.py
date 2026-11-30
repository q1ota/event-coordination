"""Open the real U3 dialogs in a console with two synthetic Telegram accounts."""
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from event_coordination.bot.__main__ import load_config, setup
from event_coordination.bot.model import Incoming
from event_coordination.identity.admission import AdmissionPolicy
from event_coordination.identity.bootstrap import BootstrapService
from event_coordination.identity.repository import IdentityRepository


def demo():
    config = load_config(Path(__file__).with_name("u3_config.json"))
    with TemporaryDirectory() as directory:
        path = Path(directory)
        bot = setup(config, path)
        gateway = bot.gateway
        gateway.start_registration(1001)
        gateway.update_my_profile(1001, display_name="Координатор стенда", territory_id="kazan",
                                  birth_date=date(1990, 1, 1), interests=("education",),
                                  help_types=("организация",))
        for kind in ("rules", "personal_data"):
            gateway.accept_my_consent(1001, consent_type=kind, version="demo-1")
        gateway.submit_my_registration(1001)
        repo = IdentityRepository(path / "identity.sqlite", age_policy=bot.ages)
        policy = AdmissionPolicy(bot.ages.parental_consent_age, "demo-1", "demo-1", "demo-1")
        BootstrapService(repo, policy=policy).initialize(1001, operator_ref="local-demo", reason="Стенд")
        print("1001 — координатор, 1002 — новый участник. /user 1001 и /user 1002 переключают аккаунт.")
        print("Введите номер кнопки или текст. /exit завершает демонстрацию.")
        sender = 1002
        message = Incoming(sender, str(uuid4()), text="/start")
        while True:
            reply = bot.handle(message)
            print(f"\n[{sender}] {reply.text}")
            for index, button in enumerate(reply.buttons, start=1):
                print(f"{index}. {button.label}")
            value = input("> ").strip()
            if value == "/exit":
                return
            callback = ""
            if value in {"/user 1001", "/user 1002"}:
                sender = int(value.split()[1])
                value = "/start"
            elif value.isdecimal() and len(value) < 3 and 1 <= int(value) <= len(reply.buttons):
                callback = reply.buttons[int(value) - 1].callback
                value = ""
            elif value.startswith("/text "):
                value = value[6:]
            message = Incoming(sender, str(uuid4()), text=value, callback=callback)


if __name__ == "__main__":
    try:
        demo()
    except (EOFError, KeyboardInterrupt):
        pass
