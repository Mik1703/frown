$env:PYTHONPATH = "$PSScriptRoot\src;$env:PYTHONPATH"
python -m frown.cli @args
