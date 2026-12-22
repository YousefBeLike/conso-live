"""Builds dist/conso-live.mcpb, the Claude Desktop extension."""
import os
import zipfile

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
FILES = {name: os.path.join('desktop', name) for name in ('manifest.json', 'server.py', 'widget.html', 'icon.png')}
FILES['conso-watch.py'] = os.path.join('scripts', 'conso-watch.py')

os.makedirs(os.path.join(ROOT, 'dist'), exist_ok=True)
target = os.path.normpath(os.path.join(ROOT, 'dist', 'conso-live.mcpb'))
with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as bundle:
    for name, path in FILES.items():
        bundle.write(os.path.join(ROOT, path), name)
print(target)
