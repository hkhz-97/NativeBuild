# Install a pilot package

Most people can use the [one-line install](https://github.com/hkhz-97/NativeBuild#install) instead.

The package contains the CLI for Apple silicon Macs and can include the desktop preview. It installs for one user without root access. A package signed ad hoc is for local testing only.

## Install

Compare the SHA-256 of the archive with the value from the person who built it. Then unpack and install it.

```sh
shasum -a 256 nativebuild.tar.gz
tar -xzf nativebuild.tar.gz
nativebuild-*/install.sh install
```

The installer checks every file and the code signature. It writes to `~/.local/lib/nativebuild` and links `~/.local/bin/nativebuild`. Add `~/.local/bin` to your search path if needed. Pass another absolute prefix as the second argument. If another program owns the link, the installer stops.

Projects still need their own tools, such as Node. No Docker installation is needed for native checks. If the package includes the desktop preview, copy it to your applications folder yourself.

To connect a coding client, use `nativebuild agent install CLIENT`. Run it again after an update.

## Update and roll back

Install a newer package the same way. The previous version stays on disk.

```sh
~/.local/lib/nativebuild/current/install.sh status
~/.local/lib/nativebuild/current/install.sh rollback
```

A rollback changes only the program. It does not change the state in `~/.nativebuild`. Before an update, stop active runs and copy that folder if you need its history. An older release refuses a state format that it does not know.

## Turn off one project

NativeBuild runs nothing by itself. To stop using it for a project, run the original commands, such as `npm test`. Use `--mode native-only` to refuse image workers.

## Remove

```sh
~/.local/lib/nativebuild/current/install.sh uninstall
```

This removes the program and its link. Remove client profiles first with `nativebuild agent uninstall CLIENT`. Your projects, run history, volumes and backups stay.

## Build a package

```sh
python3 -B packaging/build.py /absolute/path/nativebuild.tar.gz --app
```

The builder removes local paths from the binary and refuses unexpected files, personal paths and common credential formats. Pass `--identity` with a Developer ID to sign for another Mac. Notarization is a separate step that this script does not perform.

The builder also writes a `.sha256` file. For the one-line install, build `nativebuild-arm64.tar.gz` from `main` without `--app` and attach both files to a new GitHub release.
