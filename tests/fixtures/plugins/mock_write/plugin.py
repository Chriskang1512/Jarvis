from jarvis.plugins.sdk import JarvisPlugin, PluginCapability


class NoteCreateCapability(PluginCapability):
    id = "test.note.create"

    def __init__(self):
        self.calls = 0

    def execute(self, input_data, context):
        self.calls += 1
        return {"id": f"mock-note-{self.calls}", "text": input_data.get("text", "")}


class Plugin(JarvisPlugin):
    def __init__(self):
        self.capability = NoteCreateCapability()

    def get_capabilities(self):
        return (self.capability,)
