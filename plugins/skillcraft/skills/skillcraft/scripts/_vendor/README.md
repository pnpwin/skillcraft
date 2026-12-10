# Bundled Python dependency

`yaml/` contains the unmodified `lib/yaml/*.py` files from [PyYAML 6.0.3](https://pypi.org/project/PyYAML/6.0.3/#files). The source archive SHA-256 is `d76623373421df22fb4cf8817020cbb7ef15c725b9d5e45f17e189bfc384190f`. The upstream license is in `PyYAML-LICENSE`.

SkillCraft uses this copy when its Python environment has no PyYAML. When updating the dependency pin in `requirements.txt`, replace these files and the license from the matching source archive and update this checksum. The bundled copy excludes native extensions, build files, and upstream tests.
