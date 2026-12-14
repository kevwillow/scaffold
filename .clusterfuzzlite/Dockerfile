# OSS-Fuzz's Python builder (atheris and PyInstaller preinstalled), pinned by
# digest. Dependabot doesn't track this image; refresh the digest by hand.
FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:519fa5a987e08af36052cb26ca80a0e6005b95b8c36acccf858b68a00b24bbd9
COPY . $SRC/scaffold
WORKDIR $SRC/scaffold
COPY .clusterfuzzlite/build.sh $SRC/
