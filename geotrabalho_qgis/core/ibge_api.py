# -*- coding: utf-8 -*-
"""
Cliente otimizado para obtenção de malhas municipais oficiais do IBGE:
  - Geociências / FTP IBGE (geoftp.ibge.gov.br): Shapefiles oficiais 1:250.000 por UF sem generalização.
  - API de Malhas v3 (servicodados.ibge.gov.br/api/v3/malhas): GeoJSON em níveis maxima, intermediaria e minima.
Inclui:
  - Cache permanente em disco (~/.geotrabalho/cache_malhas) e reaproveitamento de cache compartilhado.
  - Compressão GZIP obrigatória na API v3 (reduz a malha nacional de ~35 MB para ~830 KB).
  - Seleção automática de qualidade ("oficial" para UF/Mesorregião, "minima" para Brasil inteiro).
  - Fallback automático para API maxima caso o servidor Geociências FTP esteja indisponível.
"""

import gzip
import http.client
import io
import json
import logging
import os
import shutil
import tempfile
import zipfile
from typing import Callable, Dict, Iterable, List, Optional
from urllib.parse import urlparse

LOGGER = logging.getLogger("GeoTrabalho")

VALID_BRAZIL_UFS = {
    "AC", "AL", "AM", "AP", "BA", "CE", "DF", "ES", "GO",
    "MA", "MG", "MS", "MT", "PA", "PB", "PE", "PI", "PR",
    "RJ", "RN", "RO", "RR", "RS", "SC", "SE", "SP", "TO",
}

IBGE_MACRO_REGIONS = [
    ("1", "Norte"),
    ("2", "Nordeste"),
    ("3", "Sudeste"),
    ("4", "Sul"),
    ("5", "Centro-Oeste"),
]

ALLOWED_IBGE_HOST = "servicodados.ibge.gov.br"
ALLOWED_IBGE_HOSTS = {"servicodados.ibge.gov.br", "geoftp.ibge.gov.br"}
OFFICIAL_SHAPEFILE_YEARS = ("2025", "2024")
OFFICIAL_SHAPEFILE_EXTS = (".shp", ".shx", ".dbf", ".prj", ".cpg", ".qmd")


def get_persistent_cache_dir() -> str:
    """Retorna diretório permanente de cache de malhas no perfil do usuário."""
    candidates = [
        os.path.join(os.path.expanduser("~"), ".geotrabalho", "cache_malhas"),
        os.path.join(tempfile.gettempdir(), "geotrabalho_ibge_cache"),
    ]
    for path in candidates:
        try:
            os.makedirs(path, exist_ok=True)
            return path
        except OSError:
            continue
    return tempfile.gettempdir()


def _atomic_write_bytes(path: str, data: bytes) -> None:
    """Grava em arquivo temporário e renomeia, para nunca deixar um cache pela metade."""
    tmp_path = f"{path}.part"
    with open(tmp_path, "wb") as f:
        f.write(data)
    os.replace(tmp_path, path)


def _atomic_write_json(path: str, obj: Dict) -> None:
    _atomic_write_bytes(path, json.dumps(obj, ensure_ascii=False).encode("utf-8"))


class IbgeMalhasClient:
    """Cliente com cache permanente para download de malhas municipais oficiais do IBGE (FTP Geociências e API v3)."""

    def __init__(self, cache_dir: Optional[str] = None):
        self.cache_dir = cache_dir or get_persistent_cache_dir()
        os.makedirs(self.cache_dir, exist_ok=True)
        self.shared_cache_dirs = [
            os.path.join(os.path.expanduser("~"), ".geosidra", "cache_malhas"),
            os.path.join(os.path.expanduser("~"), ".geocomex", "cache_malhas"),
        ]

    @staticmethod
    def _fetch_bytes_https(url: str, timeout: int = 180) -> Optional[bytes]:
        """Faz download direto via HTTPS com suporte explícito a GZIP e timeout estendido."""
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.netloc not in ALLOWED_IBGE_HOSTS:
            raise ValueError(f"Host ou protocolo não permitido para o IBGE: {url}")

        path_query = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        conn = http.client.HTTPSConnection(parsed.netloc, timeout=timeout)
        try:
            conn.request(
                "GET",
                path_query,
                headers={
                    "User-Agent": "QGIS-GeoTrabalho-Plugin/1.1",
                    "Accept": "application/vnd.geo+json, application/json, application/zip, */*",
                    "Accept-Encoding": "gzip, deflate",
                    "Connection": "close",
                },
            )
            resp = conn.getresponse()
            if resp.status != 200:
                LOGGER.warning("Servidor IBGE retornou HTTP %s para %s", resp.status, url)
                return None
            raw = resp.read()
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            return raw
        except Exception as exc:
            LOGGER.warning("Falha em _fetch_bytes_https (%s): %s", url, exc)
            return None
        finally:
            conn.close()

    @staticmethod
    def _fetch_bytes_qgis(url: str) -> Optional[bytes]:
        """Fallback via QgsBlockingNetworkRequest (útil quando o usuário usa proxy configurado no QGIS)."""
        try:
            from qgis.core import QgsBlockingNetworkRequest
            from qgis.PyQt.QtCore import QUrl
            from qgis.PyQt.QtNetwork import QNetworkRequest

            qreq = QNetworkRequest(QUrl(url))
            qreq.setRawHeader(b"User-Agent", b"QGIS-GeoTrabalho-Plugin/1.1")
            qreq.setRawHeader(b"Accept", b"application/vnd.geo+json, application/json, application/zip, */*")
            qreq.setRawHeader(b"Accept-Encoding", b"gzip, deflate")
            blocker = QgsBlockingNetworkRequest()
            err = blocker.get(qreq)
            if err == QgsBlockingNetworkRequest.ErrorCode.NoError:
                raw = bytes(blocker.reply().content())
                if raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                return raw
        except (ImportError, AttributeError, RuntimeError, OSError):
            return None
        return None

    @classmethod
    def _fetch_raw_geojson_bytes(cls, url: str, timeout: int = 180) -> bytes:
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.netloc not in ALLOWED_IBGE_HOSTS:
            raise ValueError(f"Host ou protocolo não permitido para o IBGE: {url}")

        raw = cls._fetch_bytes_https(url, timeout=timeout)
        if not raw:
            raw = cls._fetch_bytes_qgis(url)
        if not raw:
            raise RuntimeError(f"Não foi possível baixar a malha do IBGE ({url}). Verifique sua conexão.")
        return raw

    @classmethod
    def _fetch_json(cls, url: str, timeout: int = 180) -> Dict:
        raw = cls._fetch_raw_geojson_bytes(url, timeout=timeout)
        return json.loads(raw.decode("utf-8"))

    def _find_cached_official_shp(self, uf_clean: str) -> Optional[str]:
        """Procura Shapefile oficial em cache local ou compartilhado e valida seus componentes."""
        for yr in OFFICIAL_SHAPEFILE_YEARS:
            folder_name = f"malha_mun_{uf_clean}_oficial_{yr}"
            shp_name = f"{uf_clean}_Municipios_{yr}.shp"
            dbf_name = f"{uf_clean}_Municipios_{yr}.dbf"
            shx_name = f"{uf_clean}_Municipios_{yr}.shx"

            local_dir = os.path.join(self.cache_dir, folder_name)
            local_shp = os.path.join(local_dir, shp_name)
            if (
                os.path.exists(local_shp)
                and os.path.getsize(local_shp) > 500
                and os.path.exists(os.path.join(local_dir, dbf_name))
                and os.path.exists(os.path.join(local_dir, shx_name))
            ):
                return local_shp

            for shared_root in self.shared_cache_dirs:
                shared_dir = os.path.join(shared_root, folder_name)
                shared_shp = os.path.join(shared_dir, shp_name)
                if (
                    os.path.exists(shared_shp)
                    and os.path.getsize(shared_shp) > 500
                    and os.path.exists(os.path.join(shared_dir, dbf_name))
                    and os.path.exists(os.path.join(shared_dir, shx_name))
                ):
                    try:
                        stage_dir = f"{local_dir}.part"
                        if os.path.exists(stage_dir):
                            shutil.rmtree(stage_dir, ignore_errors=True)
                        shutil.copytree(shared_dir, stage_dir)
                        if os.path.exists(local_dir):
                            shutil.rmtree(local_dir, ignore_errors=True)
                        os.replace(stage_dir, local_dir)
                        return local_shp
                    except OSError:
                        return shared_shp
        return None

    def fetch_uf_official_shapefile(
        self,
        uf: str,
        progress_callback: Optional[Callable[[int, str], None]] = None,
    ) -> str:
        """
        Baixa e cacheia o Shapefile oficial sem generalização (1:250.000) do portal de
        Geociências do IBGE (geoftp.ibge.gov.br) para uma UF.
        Em caso de indisponibilidade do FTP, realiza fallback automático para a API v3 (qualidade=maxima).
        """
        uf_clean = (uf or "").strip().upper()
        if uf_clean not in VALID_BRAZIL_UFS:
            return self.fetch_uf_geojson("BR", qualidade="minima", progress_callback=progress_callback)

        cached_shp = self._find_cached_official_shp(uf_clean)
        if cached_shp:
            if progress_callback:
                progress_callback(92, f"Carregando malha oficial IBGE ({uf_clean}) do cache local...")
            return cached_shp

        for yr in OFFICIAL_SHAPEFILE_YEARS:
            url = (
                f"https://geoftp.ibge.gov.br/organizacao_do_territorio/malhas_territoriais/"
                f"malhas_municipais/municipio_{yr}/UFs/{uf_clean}/{uf_clean}_Municipios_{yr}.zip"
            )
            folder_name = f"malha_mun_{uf_clean}_oficial_{yr}"
            target_dir = os.path.join(self.cache_dir, folder_name)
            stage_dir = f"{target_dir}.part"

            try:
                if progress_callback:
                    progress_callback(
                        84,
                        f"Baixando malha oficial IBGE {yr} de {uf_clean} (qualidade máxima 1:250.000)...",
                    )
                zip_bytes = self._fetch_bytes_https(url, timeout=180)
                if not zip_bytes:
                    zip_bytes = self._fetch_bytes_qgis(url)
                if not zip_bytes or len(zip_bytes) < 500:
                    continue

                if os.path.exists(stage_dir):
                    shutil.rmtree(stage_dir, ignore_errors=True)
                os.makedirs(stage_dir, exist_ok=True)

                extracted_shp: Optional[str] = None
                expected_shp_name = f"{uf_clean}_Municipios_{yr}.shp"
                with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                    for info in zf.infolist():
                        if info.is_dir():
                            continue
                        base = os.path.basename(info.filename)
                        if not base:
                            continue
                        _, ext = os.path.splitext(base)
                        if ext.lower() not in OFFICIAL_SHAPEFILE_EXTS:
                            continue
                        dest_file = os.path.join(stage_dir, base)
                        with zf.open(info, "r") as src, open(dest_file, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        if base.lower() == expected_shp_name.lower():
                            extracted_shp = base
                        elif ext.lower() == ".shp" and extracted_shp is None:
                            extracted_shp = base

                if not extracted_shp or not os.path.exists(os.path.join(stage_dir, extracted_shp)):
                    shutil.rmtree(stage_dir, ignore_errors=True)
                    continue

                # Garante nome padronizado caso o ZIP interno varie
                if extracted_shp != expected_shp_name:
                    src_stem = os.path.splitext(extracted_shp)[0]
                    dst_stem = os.path.splitext(expected_shp_name)[0]
                    for ext in OFFICIAL_SHAPEFILE_EXTS:
                        for fn in os.listdir(stage_dir):
                            if os.path.splitext(fn)[0].lower() == src_stem.lower() and os.path.splitext(fn)[1].lower() == ext:
                                os.replace(os.path.join(stage_dir, fn), os.path.join(stage_dir, dst_stem + ext))
                    extracted_shp = expected_shp_name

                if os.path.exists(target_dir):
                    shutil.rmtree(target_dir, ignore_errors=True)
                os.replace(stage_dir, target_dir)

                final_shp = os.path.join(target_dir, extracted_shp)
                if progress_callback:
                    progress_callback(93, f"Malha oficial IBGE {yr} ({uf_clean}) pronta para espacialização.")
                return final_shp
            except Exception as exc:
                LOGGER.warning("Falha ao baixar/extrair Shapefile oficial IBGE %s (%s): %s", uf_clean, yr, exc)
                if os.path.exists(stage_dir):
                    shutil.rmtree(stage_dir, ignore_errors=True)
                continue

        LOGGER.warning(
            "Fallback automático para API IBGE qualidade=maxima para %s após falha no Geociências FTP.",
            uf_clean,
        )
        return self.fetch_uf_geojson(uf_clean, qualidade="maxima", progress_callback=progress_callback)

    def _fetch_br_by_regions(
        self,
        qual_clean: str,
        cache_file: str,
        progress_callback: Optional[Callable[[int, str], None]] = None,
    ) -> str:
        """
        Baixa a malha nacional dividida pelas 5 Grandes Regiões do IBGE (Norte, Nordeste,
        Sudeste, Sul e Centro-Oeste) e unifica em um único FeatureCollection com os 5.571 municípios.
        Evita o endpoint nacional /paises/BR, que costuma dar 'The read operation timed out' no servidor do IBGE.
        """
        all_features: List[Dict] = []
        req_timeout = 180 if qual_clean != "minima" else 60
        for idx, (reg_code, reg_name) in enumerate(IBGE_MACRO_REGIONS, start=1):
            if progress_callback:
                progress_callback(
                    82 + int((idx - 1) * 2.4),
                    f"Baixando malha municipal ({qual_clean}): Região {reg_name} ({idx}/5) na API do IBGE...",
                )
            reg_url = (
                f"https://servicodados.ibge.gov.br/api/v3/malhas/regioes/{reg_code}"
                f"?formato=application/vnd.geo+json&qualidade={qual_clean}&intrarregiao=municipio"
            )
            data = self._fetch_json(reg_url, timeout=req_timeout)
            feats = data.get("features", [])
            all_features.extend(feats)
            LOGGER.info("Região %s (%s) carregada com %d municípios.", reg_name, reg_code, len(feats))

        if not all_features:
            raise RuntimeError("Nenhum município foi retornado pela API do IBGE ao consultar as regiões.")

        combined_geojson = {
            "type": "FeatureCollection",
            "features": all_features,
        }
        _atomic_write_json(cache_file, combined_geojson)
        if progress_callback:
            progress_callback(94, f"Malha nacional consolidada ({len(all_features)} municípios) com sucesso.")
        return cache_file

    def fetch_uf_geojson(
        self,
        uf: str,
        qualidade: str = "auto",
        progress_callback: Optional[Callable[[int, str], None]] = None,
    ) -> str:
        uf_clean = (uf or "BR").strip().upper()
        is_br = uf_clean == "BR" or uf_clean not in VALID_BRAZIL_UFS
        if is_br:
            uf_clean = "BR"

        qual_clean = (qualidade or "auto").strip().lower()
        if not is_br:
            if qual_clean in ("auto", "oficial") or qual_clean not in ("minima", "intermediaria", "maxima"):
                return self.fetch_uf_official_shapefile(uf_clean, progress_callback=progress_callback)
        else:
            if qual_clean in ("auto", "minima") or qual_clean not in ("minima", "intermediaria", "maxima", "oficial"):
                # Para o Brasil inteiro (5.571 municípios), 'minima' tem ~830 KB gzipped (< 1s de download)
                qual_clean = "minima"
            elif qual_clean == "oficial":
                qual_clean = "maxima"

        cache_file = os.path.join(self.cache_dir, f"malha_mun_{uf_clean}_{qual_clean}.geojson")
        if os.path.exists(cache_file) and os.path.getsize(cache_file) > 1000:
            if progress_callback:
                progress_callback(92, f"Carregando malha municipal ({uf_clean}) do cache local...")
            return cache_file

        if is_br:
            # Baixa direto pelas 5 Grandes Regiões para evitar 'The read operation timed out' no IBGE
            return self._fetch_br_by_regions(qual_clean, cache_file, progress_callback=progress_callback)

        url = (
            f"https://servicodados.ibge.gov.br/api/v3/malhas/estados/{uf_clean}"
            f"?formato=application/vnd.geo+json&qualidade={qual_clean}&intrarregiao=municipio"
        )
        raw_bytes = self._fetch_raw_geojson_bytes(url, timeout=120)
        if b"FeatureCollection" in raw_bytes[:512]:
            _atomic_write_bytes(cache_file, raw_bytes)
            return cache_file

        geojson_data = json.loads(raw_bytes.decode("utf-8"))
        _atomic_write_json(cache_file, geojson_data)
        return cache_file

    def fetch_geojson_for_ufs(
        self,
        ufs: Iterable[str],
        qualidade: str = "auto",
        progress_callback: Optional[Callable[[int, str], None]] = None,
    ) -> str:
        valid_ufs = sorted({u.strip().upper() for u in (ufs or []) if u and u.strip().upper() in VALID_BRAZIL_UFS})
        qual_clean = (qualidade or "auto").strip().lower()

        if not valid_ufs or len(valid_ufs) > 9:
            br_qual = "minima" if qual_clean == "auto" else qual_clean
            if progress_callback:
                progress_callback(86, f"Obtendo malha municipal nacional (BR - qualidade {br_qual})...")
            return self.fetch_uf_geojson("BR", qualidade=br_qual, progress_callback=progress_callback)

        if len(valid_ufs) == 1:
            uf = valid_ufs[0]
            if progress_callback:
                progress_callback(86, f"Obtendo malha municipal de {uf} no IBGE...")
            return self.fetch_uf_geojson(uf, qualidade=qual_clean, progress_callback=progress_callback)

        combined_key = "_".join(valid_ufs)
        if qual_clean == "oficial":
            manifest_path = os.path.join(self.cache_dir, f"malha_multi_{combined_key}_oficial.manifest.json")
            if os.path.exists(manifest_path) and os.path.getsize(manifest_path) > 10:
                try:
                    with open(manifest_path, "r", encoding="utf-8") as mf:
                        mdata = json.load(mf)
                    cached_paths = mdata.get("paths") or []
                    if (
                        len(cached_paths) == len(valid_ufs)
                        and all(os.path.exists(p) and os.path.getsize(p) > 500 for p in cached_paths)
                    ):
                        if progress_callback:
                            progress_callback(92, f"Carregando malha oficial ({combined_key}) do cache local...")
                        return manifest_path
                except (OSError, ValueError):
                    pass

            paths: List[str] = []
            for idx, uf in enumerate(valid_ufs):
                if progress_callback:
                    progress_callback(
                        84 + int((idx / len(valid_ufs)) * 9),
                        f"Baixando malha oficial IBGE de {uf} ({idx + 1}/{len(valid_ufs)})...",
                    )
                paths.append(self.fetch_uf_official_shapefile(uf, progress_callback=progress_callback))
            _atomic_write_json(manifest_path, {"type": "MultiLayerManifest", "paths": paths})
            return manifest_path

        if qual_clean == "auto" or qual_clean not in ("minima", "intermediaria", "maxima"):
            eff_qual = "maxima" if len(valid_ufs) <= 4 else "intermediaria"
        else:
            eff_qual = qual_clean

        combined_path = os.path.join(self.cache_dir, f"malha_multi_{combined_key}_{eff_qual}.geojson")
        if os.path.exists(combined_path) and os.path.getsize(combined_path) > 1000:
            if progress_callback:
                progress_callback(92, f"Carregando malha combinada ({combined_key}) do cache local...")
            return combined_path

        all_features: List[Dict] = []
        for idx, uf in enumerate(valid_ufs):
            if progress_callback:
                progress_callback(
                    85 + int((idx / len(valid_ufs)) * 9),
                    f"Baixando malha municipal de {uf} ({eff_qual}) na API do IBGE...",
                )
            uf_path = self.fetch_uf_geojson(uf, eff_qual)
            with open(uf_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                all_features.extend(data.get("features", []))

        combined_geojson = {
            "type": "FeatureCollection",
            "features": all_features,
        }
        _atomic_write_json(combined_path, combined_geojson)
        return combined_path
