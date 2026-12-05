"""Modified Rabbit Plugins runtime bundled with BookOasis.

Original Rabbit Plugins: https://github.com/daydreamrabbit/rabbit_plugins
Metadata processing also derives from https://github.com/daydreamrabbit/detail_studio.
See the accompanying LICENSE for the GNU Affero General Public License, version 3.
"""

from .rabbit_plugins import PLUGIN_VERSION, RabbitPluginsMetadataProvider

__all__ = ['RabbitPluginsMetadataProvider', 'PLUGIN_VERSION']
