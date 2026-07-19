FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends libhdf4-alt-dev \
    && rm -rf /var/lib/apt/lists/*

RUN pip install \
    h5py==3.16.0 \
    netCDF4==1.7.4 \
    pyhdf==0.11.6 \
    rasterio==1.4.4

WORKDIR /workspace
USER 65534:65534
