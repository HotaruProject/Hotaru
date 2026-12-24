from heroku import loader, utils


class CounterMod(loader.Module):
    strings = {"name": "Counter"}

    async def countcmd(self, message):
        n = self.get("count", 0) + 1
        self.set("count", n)
        await utils.answer(message, str(n))
