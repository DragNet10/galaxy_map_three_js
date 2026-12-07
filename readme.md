# Galaxy Map Generator

## System
Ubuntu or Windows running git bash (vscode works bu I'm not a fan)

## Where to get three.js
This requires three.js must be r68 (old, but has fewer dependencies)

```bash
git clone https://github.com/mrdoob/three.js.git && cd three.js/ &&  git checkout r68
```

## Example usage
Default path to three.js/ is in the same folder as this project.
```bash
python3 g.py ~/projects --mode directory --depth 2  --output projects.html
```

