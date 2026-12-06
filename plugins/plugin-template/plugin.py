from jarvis.plugins.sdk import JarvisPlugin, PluginCapability


class ExampleCapability(PluginCapability):
    id = "example.read"

    def execute(self, input_data, context):
        return {"message": str(input_data.get("message", "Hello from a Jarvis Plugin"))}


class Plugin(JarvisPlugin):
    def get_capabilities(self):
        return (ExampleCapability(),)
