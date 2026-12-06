from jarvis.plugins.sdk import JarvisPlugin, PluginCapability


class BrokenCapability(PluginCapability):
    id = "test.broken.read"

    def execute(self, input_data, context):
        raise RuntimeError("simulated plugin failure")


class Plugin(JarvisPlugin):
    def get_capabilities(self):
        return (BrokenCapability(),)
