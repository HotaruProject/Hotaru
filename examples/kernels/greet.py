from .. import loader, utils

__version__ = (1, 1, 0)


@loader.tds
class GreetMod(loader.Module):
    strings = {"name": "Greet", "hello": "Hello, {}!"}
    strings_ru = {"hello": "Привет, {}!"}

    @loader.command(alias="hi")
    async def greet(self, message):
        name = utils.get_args_raw(message) or "Hotaru"
        await utils.answer(message, self.strings("hello").format(utils.escape_html(name)))
