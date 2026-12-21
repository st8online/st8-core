# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Стартовые функции расчёта отчётов.

Каждая функция получает ``filters`` и ``report_context``. Она должна записывать
строки в ``report_context['collection']`` и обязательно добавлять к каждой из
них ``report_user_id`` и ``report_run_id``.
"""

from datetime import datetime
import pandas as pd
from app_db import (
    get_collection,
    get_mongo_client,
)

def oborot_1c(type_shet, coll_raw_js):
    """Возвращает обороты по банковским счетам 51 и 55 из данных 1С."""
    dtkt = type_shet["dtkt"]

    if type_shet["schet"] == "51":
        schet = "51"
    if type_shet["schet"] == "55":
        schet = {"$regex": "^55\\."}

    aggr = [
        {
            "$match": {
                "date_doc_monga": {"$lt": type_shet["next_month"]},
                "type": "Движения",
                "type_podRazdel": "Хозрасчетный",
                f"data.Счет{dtkt}.Представление": schet,
                f"data.ВидСубконто{dtkt}1.Представление": "Банковские счета",
            }
        },
        {
            "$addFields": {
                "dateOnly": {"$dateTrunc": {"date": "$date_doc_monga", "unit": "day"}}
            }
        },
        {
            "$group": {
                "_id": {
                    "date": "$dateOnly",
                    "name": f"$data.Субконто{dtkt}1.Представление",
                    "uid": f"$data.Субконто{dtkt}1.Ссылка",
                },
                "Сумма": {"$sum": "$data.Сумма"},
            }
        },
        {
            "$project": {
                "_id": 0,
                "date": "$_id.date",
                "name": "$_id.name",
                "uid": "$_id.uid",
                "Сумма": 1,
            }
        },
        {"$sort": {"date": 1}},
    ]

    return list(coll_raw_js.aggregate(aggr))


def oborot_kassa(type_shet, coll_reestr_provodki):
    """Возвращает кассовые обороты из реестра проводок по дням."""
    dtkt = type_shet["dtkt"]
    if dtkt == "Дт":
        schetdtkt = "schetdt"
    if dtkt == "Кт":
        schetdtkt = "schetkt"

    aggr = [
        {
            "$match": {
                "period": {"$lt": type_shet["next_month"]},
                "istochnik": "cash",
                "current_posting": True,
                schetdtkt: "kassa",
            }
        },
        {
            "$addFields": {
                "dateOnly": {"$dateTrunc": {"date": "$period", "unit": "day"}}
            }
        },
        {"$group": {"_id": {"date": "$dateOnly"}, "Сумма": {"$sum": "$summa"}}},
        {
            "$project": {
                "_id": 0,
                "date": "$_id.date",
                "uid": "kassa",
                "Сумма": 1,
            }
        },
        {"$sort": {"date": 1}},
    ]

    return list(coll_reestr_provodki.aggregate(aggr))

def oborot_reestr_provodk(type_shet, coll_reestr_provodki):
    """Возвращает суммы оборотов из реестра проводок за период."""

    coll_scheta_1c = get_collection("spr_scheta_1c")
    sp_shet_db = list(coll_scheta_1c.find({"group" : {"$in" : ["51", "55"]}}, {"_id" : 0}))

    dict_shet = {}
    for item in sp_shet_db:
        dict_shet.setdefault(item["group"], []).append(item["_sid"])

    aggr = [
        {
            '$match': {
                'period': {
                    '$gte': type_shet["period_start"],
                    '$lt': type_shet["next_month"]
                },
                'current_posting': True,
                '$or': [
                    {'istochnik': 'bank'},
                    {'istochnik': 'cash'}
                ]
            }
        },
        {
            '$group': {
                '_id': None,

                'summa_51_dt': {'$sum': {'$cond': [{'$in': ['$schetdt', dict_shet["51"]]},'$summa',0]}},
                'summa_55_dt': {'$sum': {'$cond': [{'$in': ['$schetdt', dict_shet["55"]]},'$summa',0]}},
                'summa_kassa_dt': {'$sum': {'$cond': [{'$eq': ['$schetdt', 'kassa']},'$summa',0]}},

                'summa_51_kt': {'$sum': {'$cond': [{'$in': ['$schetkt', dict_shet["51"]]},'$summa',0]}},
                'summa_55_kt': {'$sum': {'$cond': [{'$in': ['$schetkt', dict_shet["55"]]},'$summa',0]}},
                'summa_kassa_kt': {'$sum': {'$cond': [{'$eq': ['$schetkt', 'kassa']},'$summa',0]}}
            }
        },
        {
            '$project': {
                '_id': 0
            }
        }
    ]
    # data = next(coll_reestr_provodki.aggregate(aggr), {})
    return next(coll_reestr_provodki.aggregate(aggr), {})


def calc_daily_balance(sp_dt_db, sp_kt_db, report_context):
    """Рассчитывает ежедневные остатки по оборотам и корректировкам."""

    coll_korr_ostatki = get_collection("spr_korr_ostatki")
    coll_spr_balans_shet = get_collection("spr_balans_shet")

    # доп данные для расчетов
    spr_balans_shet = {x["uid"] : x for x in coll_spr_balans_shet.find({})}
    sp_korr_db = [{
        **x,
        "uid" : x["name"]
        }
        for x in coll_korr_ostatki.find({},{"_id" : 0})
        ]

    df_dt = pd.DataFrame(sp_dt_db)
    if not df_dt.empty:
        df_dt = df_dt.rename(columns={"Сумма": "dt"})
        df_dt["date"] = pd.to_datetime(df_dt["date"]).dt.normalize()
        df_dt = df_dt.groupby(["date", "uid"], as_index=False)["dt"].sum()
    else:
        df_dt = pd.DataFrame(columns=["date", "uid", "dt"])

    df_kt = pd.DataFrame(sp_kt_db)
    if not df_kt.empty:
        df_kt = df_kt.rename(columns={"Сумма": "kt"})
        df_kt["date"] = pd.to_datetime(df_kt["date"]).dt.normalize()
        df_kt = df_kt.groupby(["date", "uid"], as_index=False)["kt"].sum()
    else:
        df_kt = pd.DataFrame(columns=["date", "uid", "kt"])

    df_korr = pd.DataFrame(sp_korr_db)
    if not df_korr.empty:
        df_korr = df_korr.rename(
            columns={"date_korr": "date", "ostatok_na_datu": "korr"}
        )
        df_korr["date"] = pd.to_datetime(df_korr["date"]).dt.normalize()
        df_korr["update_at_ui"] = pd.to_datetime(df_korr["update_at_ui"])
        df_korr = (
            df_korr.sort_values(["date", "uid", "update_at_ui"], na_position="first")
            .drop_duplicates(subset=["date", "uid"], keep="last")
            [["date", "uid", "korr"]]
            .reset_index(drop=True)
        )
    else:
        df_korr = pd.DataFrame(columns=["date", "uid", "korr"])

    df = pd.merge(df_dt, df_kt, on=["date", "uid"], how="outer")
    df = pd.merge(df, df_korr, on=["date", "uid"], how="outer")
    df["dt"] = df["dt"].fillna(0.0).astype(float)
    df["kt"] = df["kt"].fillna(0.0).astype(float)
    df = df.sort_values(["uid", "date"]).reset_index(drop=True)

    result = []
    for uid, group in df.groupby("uid", sort=False):
        previous_balance = 0.0
        for row in group.itertuples(index=False):
            start_balance = previous_balance
            end_balance = start_balance + float(row.dt) - float(row.kt)
            if pd.notna(row.korr):
                end_balance = float(row.korr)

            sh_balans = spr_balans_shet.get(uid)
            result.append({
                "date": row.date,
                "uid": uid,
                "start_balance": start_balance,
                "dt": float(row.dt),
                "kt": float(row.kt),
                "summa_balance": end_balance,
                "type": sh_balans["type"],
                "shet": sh_balans["shet"],
                "report_user_id": report_context["report_user_id"],
                "report_run_id": report_context["report_run_id"],
            })
            previous_balance = end_balance

    return result

def calculate_empty_report(filters, report_context):
    """Безопасный пример расчёта, который можно заменить прикладной логикой."""
    report_context["collection"].insert_one(
        {
            "result": "Заготовка расчёта",
            "report_user_id": report_context["report_user_id"],
            "report_run_id": report_context["report_run_id"],
        }
    )

    print (filters, report_context)
    return {
        "message": "Расчёт выполнен. Добавьте прикладную логику в reports/calculation.py.",
        "rows_written": 1,
        "finished_at": datetime.now(),
    }


def calculate_dds_report(filters, report_context):
    """Расчёт, ДДС Отчета."""

    filter_date = filters.get("period")
    if not filter_date:
        return {
            "message": "Не выбран период !!!",
        }

    def calc_bank_balances_for_period(period):
        """Возвращает остатки по счетам 51 и 55 на границы выбранного месяца."""
        period_date = datetime.fromisoformat(period)
        period_start = period_date.replace(
            day=1,
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )

        if period_start.month == 12:
            next_month = period_start.replace(
                year=period_start.year + 1,
                month=1,
            )
        else:
            next_month = period_start.replace(month=period_start.month + 1)

        previous_month_end = period_start - pd.Timedelta(days=1)
        period_end = next_month - pd.Timedelta(days=1)

        # db_brg_1c = get_mongo_client()["BRG_1С"]
        # coll_raw_js = db_brg_1c["raw_js"]
        coll_raw_js = get_collection("raw_js_anonim")
        coll_reestr_provodki = get_collection("reestr_provodki")

        # Обороты запрашиваем по всей истории до первого дня следующего месяца.
        # Поэтому calc_daily_balance может корректно рассчитать остаток на любую
        # границу выбранного периода.
        oborot_51_dt = oborot_1c(
            {"dtkt": "Дт", "schet": "51", "next_month": next_month},
            coll_raw_js,
        )
        oborot_51_kt = oborot_1c(
            {"dtkt": "Кт", "schet": "51", "next_month": next_month},
            coll_raw_js,
        )
        oborot_55_dt = oborot_1c(
            {"dtkt": "Дт", "schet": "55", "next_month": next_month},
            coll_raw_js,
        )
        oborot_55_kt = oborot_1c(
            {"dtkt": "Кт", "schet": "55", "next_month": next_month},
            coll_raw_js,
        )
        oborot_kassa_dt = oborot_kassa(
            {"dtkt" : "Дт", "next_month" : next_month},
            coll_reestr_provodki,
        )
        oborot_kassa_kt = oborot_kassa(
            {"dtkt" : "Кт", "next_month" : next_month},
            coll_reestr_provodki,
        )

        # В данных 1С общий счет 55 может иметь пустой uid. Используем тот же uid,
        # что и в расчете балансового отчета.
        for oborot in oborot_55_dt + oborot_55_kt:
            if oborot["uid"] == "00000000-0000-0000-0000-000000000000":
                oborot["uid"] = "shet_55"

        bank_balances = calc_daily_balance(
            oborot_51_dt + oborot_55_dt + oborot_kassa_dt,
            oborot_51_kt + oborot_55_kt + oborot_kassa_kt,
            report_context,
        )
        balances_df = pd.DataFrame(bank_balances)

        def get_summa_on_date(shet, target_date):
            if balances_df.empty:
                return 0.0

            eligible_balances = balances_df[
                (balances_df["shet"] == shet)
                & (pd.to_datetime(balances_df["date"]).dt.normalize() <= target_date)
            ]
            if eligible_balances.empty:
                return 0.0

            # Для каждого банковского счета выбираем ближайший остаток
            # на целевую дату или ранее, затем суммируем счета.
            last_balances = (
                eligible_balances.sort_values(["uid", "date"])
                .groupby("uid", as_index=False)
                .tail(1)
            )
            return round(float(last_balances["summa_balance"].sum()), 2)

        def get_oborot_summa(shet, column):
            if balances_df.empty:
                return 0.0

            period_balances = balances_df[
                (balances_df["shet"] == shet)
                & (pd.to_datetime(balances_df["date"]).dt.normalize() >= period_start)
                & (pd.to_datetime(balances_df["date"]).dt.normalize() <= period_end)
            ]
            return round(float(period_balances[column].sum()), 2)

        oborot_jp = oborot_reestr_provodk({
            "period_start" : period_start,
            "next_month" : next_month,
            },
            coll_reestr_provodki)

        # 'summa_51_dt': {'$sum': {'$cond': [{'$in': ['$schetdt', dict_shet["51"]]},'$summa',0]}},
        # 'summa_55_dt': {'$sum': {'$cond': [{'$in': ['$schetdt', dict_shet["55"]]},'$summa',0]}},
        # 'summa_kassa_dt': {'$sum': {'$cond': [{'$eq': ['$schetdt', 'kassa']},'$summa',0]}},

        # 'summa_51_kt': {'$sum': {'$cond': [{'$in': ['$schetkt', dict_shet["51"]]},'$summa',0]}},
        # 'summa_55_kt': {'$sum': {'$cond': [{'$in': ['$schetkt', dict_shet["55"]]},'$summa',0]}},
        # 'summa_kassa_kt': {'$sum': {'$cond': [{'$eq': ['$schetkt', 'kassa']},'$summa',0]}}

        return {
            "start_summa_51":       get_summa_on_date("51", previous_month_end),
            "start_summa_55":       get_summa_on_date("55", previous_month_end),
            "start_summa_kassa":    get_summa_on_date("kassa", previous_month_end),
            "end_summa_51":         get_summa_on_date("51", period_end),
            "end_summa_55":         get_summa_on_date("55", period_end),
            "end_summa_kassa":      get_summa_on_date("kassa", period_end),
            "dt_summa_51":          get_oborot_summa("51", "dt"),
            "kt_summa_51":          get_oborot_summa("51", "kt"),
            "dt_summa_55":          get_oborot_summa("55", "dt"),
            "kt_summa_55":          get_oborot_summa("55", "kt"),
            "dt_summa_kassa":       get_oborot_summa("kassa", "dt"),
            "kt_summa_kassa":       get_oborot_summa("kassa", "kt"),
            "dt_summa_51_jp":       oborot_jp["summa_51_dt"],
            "kt_summa_51_jp":       oborot_jp["summa_51_kt"],
            "dt_summa_55_jp":       oborot_jp["summa_55_dt"],
            "kt_summa_55_jp":       oborot_jp["summa_55_kt"],
            "dt_summa_kassa_jp":    oborot_jp["summa_kassa_dt"],
            "kt_summa_kassa_jp":    oborot_jp["summa_kassa_kt"],
        }

    bank_balances = calc_bank_balances_for_period(filter_date)

    # Шаблон отчета 
    coll_report_otchet_dds = get_collection("spr_otchet_dds")
    report_otchet_dds_raw = list(coll_report_otchet_dds.find({}, {"_id": 0}))

    # сопоставление статей отчета с 1С
    coll_stddsotchet = get_collection("sprstddsotchet")
    spr_dds_otshet_to_1c_raw = list(coll_stddsotchet.find({"tip" : "2", "dopstatya" : False, "st_dds_1c" : {"$ne" : None}}, {"_id": 0, "uid" : 1, "st_dds_1c" : 1}))
    spr_dds_otshet_to_1c = {x["uid"] : x["st_dds_1c"] for x in spr_dds_otshet_to_1c_raw}


    # добавляем сопоставленные статьи 1С
    sprotchetdds = []
    for item in report_otchet_dds_raw:
        item.update({
            "report_user_id" : report_context["report_user_id"],
            "report_run_id" : report_context["report_run_id"]
        })
        item.pop("filtr", None)
        item.pop("filtr_bank", None)
        item.pop("filtr_kassa", None)
        name_id = item["name"]

        if item["tip"] == '2':
            item["sp_stdds"] = [name_id]
            name_id_dds_1s = spr_dds_otshet_to_1c.get(name_id)
            if name_id_dds_1s:
                item["sp_stdds"] += name_id_dds_1s

        

        sprotchetdds.append(item)
        

    EXCEPTION_ROOTS = {
    "2cca980de1917f4d2163e1ec56e4d381",
    }

    by_name = {item["name"]: item for item in sprotchetdds}

    cache = {}


    def get_uroven(name, visited=None):
        if name in cache:
            return cache[name]

        # Явные исключения — всегда уровень 0
        if name in EXCEPTION_ROOTS:
            cache[name] = 0
            return 0

        if visited is None:
            visited = set()

        if name in visited:
            raise ValueError(f"Обнаружен цикл в группах: {name}")

        visited.add(name)

        item = by_name[name]
        parent_id = item.get("gruppa")

        if parent_id is None or parent_id not in by_name:
            level = 0
        else:
            level = get_uroven(parent_id, visited) + 1

        cache[name] = level
        return level


    for item in sprotchetdds:
        uroven = get_uroven(item["name"])
        uroven_sdviga = uroven * 12
        # poryadok_rascheta = uroven_sdviga + item["sdvig_rascheta"]
        
        
        item["uroven"] = uroven
        item["uroven_sdviga"] = uroven_sdviga
        # item["poryadok_rascheta"] = poryadok_rascheta
        
    # Получаем счета
    coll_spr_scheta = get_collection("spr_scheta_1c")
    spr_scheta_raw = list(coll_spr_scheta.find({}, {"_id": 0}))

    spr_scheta = {}
    for item in spr_scheta_raw:
        # Берем часть строки до первой точки. 
        # Если точки нет (например, '51'), split() вернет саму строку целиком.
        global_account = item['name'].split('.')[0]
        
        # Добавляем uuid в список по нужному ключу
        spr_scheta.setdefault(global_account, []).append(item['_sid'])


    # Преобразуем строку в datetime
    filter_date_iso = datetime.fromisoformat(filter_date)

    # Начало выбранного месяца
    month_start = filter_date_iso.replace(
        day=1,
        hour=0,
        minute=0,
        second=0,
        microsecond=0
    )

    # Начало следующего месяца
    if month_start.month == 12:
        next_month = month_start.replace(
            year=month_start.year + 1,
            month=1
        )
    else:
        next_month = month_start.replace(
            month=month_start.month + 1
        )


    coll_reestr_provodki = get_collection("reestr_provodki")

    provodki_raw = list(
        coll_reestr_provodki.find({
            "period": {
                "$gte": month_start,
                "$lt": next_month,
            }
        })
    )

    df_provodki_all = pd.DataFrame(provodki_raw)


    sprotchetdds.sort(key=lambda item: (item["sort"]))

    # проходим по списку отсортированного шаблона отчета
    for str_otchet in sprotchetdds:

        # 51 - Р/С Входящий остаток из 1С
        if str_otchet["name"] == "a646fd717ec396e9165f5903ac970f61":
            start_summa_51 = bank_balances["start_summa_51"]
            start_summa_kassa = bank_balances["start_summa_kassa"]
            str_otchet.update({
                "summa_51" :    start_summa_51,
                "summa_55" :    0.0,
                "summa_bank" :  start_summa_51,
                "summa_kassa" : start_summa_kassa,
                })
            continue

        # 55 - Депозиты Входящий остаток из 1С
        if str_otchet["name"] == "9dc9291d902d430659b42b96949aaa88":
            start_summa_55 = bank_balances["start_summa_55"]
            str_otchet.update({
                "summa_51" :    0.0,
                "summa_55" :    start_summa_55,
                "summa_bank" :  start_summa_55,
                "summa_kassa" : 0.0,
                })
            continue

        #  51 - Р/С Поступления (Дт) из 1С
        if str_otchet["name"] == "c55e8d57cd2803853071f57d768d3894":
            dt_summa_51 = bank_balances["dt_summa_51"]
            dt_summa_kassa = bank_balances["dt_summa_kassa"]
            str_otchet.update({
                "summa_51" :    dt_summa_51,
                "summa_55" :    0.0,
                "summa_bank" :  dt_summa_51,
                "summa_kassa" : dt_summa_kassa,
                })
            continue

        #  55 - Депозиты Поступления (Дт) из 1С
        if str_otchet["name"] == "c7e794365abda9214bbd79121fe45b42":
            dt_summa_55 = bank_balances["dt_summa_55"]
            str_otchet.update({
                "summa_51" :    0.0,
                "summa_55" :    dt_summa_55,
                "summa_bank" :  dt_summa_55,
                "summa_kassa" : 0.0,
                })
            continue

        #  51 - Р/С Списания (Кт) из 1С
        if str_otchet["name"] == "5e615929b4c4e9ad16a4b23923cc8422":
            kt_summa_51 = bank_balances["kt_summa_51"]
            kt_summa_kassa = bank_balances["kt_summa_kassa"]
            str_otchet.update({
                "summa_51" :    kt_summa_51,
                "summa_55" :    0.0,
                "summa_bank" :  kt_summa_51,
                "summa_kassa" : kt_summa_kassa,
                })
            continue

        #  55 - Депозиты Списания (Кт) из 1С
        if str_otchet["name"] == "a71a2dcb8b57df892542ed282d9a48fd":
            kt_summa_55 = bank_balances["kt_summa_55"]
            str_otchet.update({
                "summa_51" :    0.0,
                "summa_55" :    kt_summa_55,
                "summa_bank" :  kt_summa_55,
                "summa_kassa" : 0.0,
                })
            continue

        # 51 - Р/С Поступления (Дт) ВЫЧИСЛЯЕМЫЙ
        if str_otchet["name"] == "b757a9b51346b91c35bb285e435be544":
            dt_summa_51_jp = bank_balances["dt_summa_51_jp"]
            dt_summa_kassa_jp = bank_balances["dt_summa_kassa_jp"]
            str_otchet.update({
                "summa_51" :    dt_summa_51_jp,
                "summa_55" :    0.0,
                "summa_bank" :  dt_summa_51_jp,
                "summa_kassa" : dt_summa_kassa_jp,
                })
            continue
        
        # 55 - Депозиты Поступления (Дт) ВЫЧИСЛЯЕМЫЙ
        if str_otchet["name"] == "a783acd155dd7dda26cd05379eaf9eac":
            dt_summa_55_jp = bank_balances["dt_summa_55_jp"]
            
            str_otchet.update({
                "summa_51" :    0.0,
                "summa_55" :    dt_summa_55_jp,
                "summa_bank" :  dt_summa_55_jp,
                "summa_kassa" : 0.0,
                })
            continue

        # 51 - Р/С Списания (Кт) ВЫЧИСЛЯЕМЫЙ
        if str_otchet["name"] == "dc759820f3d410768fa8fb35922cb744":
            kt_summa_51_jp = bank_balances["kt_summa_51_jp"]
            kt_summa_kassa_jp = bank_balances["kt_summa_kassa_jp"]
            str_otchet.update({
                "summa_51" :    kt_summa_51_jp,
                "summa_55" :    0.0,
                "summa_bank" :  kt_summa_51_jp,
                "summa_kassa" : kt_summa_kassa_jp,
                })
            continue
        
        # 55 - Депозиты Списания (Кт) ВЫЧИСЛЯЕМЫЙ
        if str_otchet["name"] == "40ad8f9403f039644ea2c3f408b16c42":
            kt_summa_55_jp = bank_balances["kt_summa_55_jp"]
            
            str_otchet.update({
                "summa_51" :    0.0,
                "summa_55" :    kt_summa_55_jp,
                "summa_bank" :  kt_summa_55_jp,
                "summa_kassa" : 0.0,
                })
            continue




        
        if str_otchet["tip"] == "2" and str_otchet.get("tip_summa"):
            
            # if str_otchet["name"] == "d895db0152fa247bf6595de48d6dae39":
            #     break
            
            tip_summa = str_otchet.get("tip_summa")
            
            if tip_summa == "dt":
                key_dtkt = "schetdt"
            
            if tip_summa == "kt":
                key_dtkt = "schetkt"

            str_otchet["filtr_bank"] = {
                "period": filter_date,
                "stdds": str_otchet["sp_stdds"],
                "istochnik": ["bank"],
                key_dtkt: spr_scheta["51"] + spr_scheta["55"],
            }
            str_otchet["filtr_kassa"] = {
                "period": filter_date,
                "stdds": str_otchet["sp_stdds"],
                "istochnik": ["cash"],
                key_dtkt: ["kassa"],
            }
            
            # Данные 1с по 51 счету    
            filtered_51 = df_provodki_all[
                df_provodki_all["stdds"].isin(str_otchet["sp_stdds"])
                & (df_provodki_all[key_dtkt].isin(spr_scheta["51"]))
                & (df_provodki_all["istochnik"] == "bank")
                & (df_provodki_all["current_posting"] == True)
            ]
            
            # Данные 1с по 51 счету    
            filtered_55 = df_provodki_all[
                df_provodki_all["stdds"].isin(str_otchet["sp_stdds"])
                & (df_provodki_all[key_dtkt].isin(spr_scheta["55"]))
                & (df_provodki_all["istochnik"] == "bank")
                & (df_provodki_all["current_posting"] == True)
            ]
            
            # Данные Касса 
            filtered_kassa = df_provodki_all[
                df_provodki_all["stdds"].isin(str_otchet["sp_stdds"])
                & (df_provodki_all[key_dtkt] == "kassa")
                & (df_provodki_all["istochnik"] == "cash")
                & (df_provodki_all["current_posting"] == True)
            ]
                    
            summa_51 =      round(float(filtered_51["summa"].sum()), 2)
            summa_55 =      round(float(filtered_55["summa"].sum()), 2)
            summa_bank =    summa_51 + summa_55
            summa_kassa =   round(float(filtered_kassa["summa"].sum()), 2)
            
            str_otchet.update({
                "summa_51" :    summa_51,
                "summa_55" :    summa_55,
                "summa_bank" :  summa_bank,
                "summa_kassa" : summa_kassa,
                })

    report_context["collection"].insert_many(sprotchetdds)
    
    return {
        "message": "Расчёт отчета ДДС выполнен.",
        "rows_written": len(sprotchetdds),
        "finished_at": datetime.now(),
    }


def calculate_balans_report(filters, report_context):
    db_brg_1c = get_mongo_client()["Tables_UI_stayt"]
    coll_raw_js = db_brg_1c["raw_js_anonim"]

    coll_reestr_provodki = get_collection("reestr_provodki")
    # coll_korr_ostatki = get_collection("spr_korr_ostatki")
    # coll_spr_balans_shet = get_collection("spr_balans_shet")

    filter_period = filters.get("period")
    filter_period_na_date = filters.get("period_na_date")

    # берем необходимую дату
    if filter_period:
        # Преобразуем строку в datetime
        filter_date_iso = datetime.fromisoformat(filter_period)
    elif filter_period_na_date:
        
        filter_date_iso = datetime.fromisoformat(filter_period_na_date)
    else:
        filter_date_iso = datetime.now()

    # подготовка даты для агрегации
    # Начало выбранного месяца
    month_start = filter_date_iso.replace(
        day=1,
        hour=0,
        minute=0,
        second=0,
        microsecond=0
    )

    # Начало следующего месяца
    if month_start.month == 12:
        next_month = month_start.replace(
            year=month_start.year + 1,
            month=1
        )
    else:
        next_month = month_start.replace(
            month=month_start.month + 1
        )

    # # доп данные для расчетов
    # spr_balans_shet = {x["uid"] : x for x in coll_spr_balans_shet.find({})}
    # sp_korr_summ = [{
    #     **x,
    #     "uid" : x["name"]
    #     }
    #     for x in coll_korr_ostatki.find({},{"_id" : 0})
    #     ]

    
    # агрегация оборотов по исходным данным 1С касса
    def oborot_1c_kassa(type_shet):
    
        dtkt = type_shet["dtkt"]
        schet = type_shet["schet"]
        uid = type_shet["uid"]
        
        next_month = type_shet["next_month"]
        
        aggr = [
            {
                '$match': {
                    'date_doc_monga': {
                        
                        '$lt': next_month
                    }, 
                    'type': 'Движения', 
                    'type_podRazdel': 'Хозрасчетный', 
                    f'data.Счет{dtkt}.Представление': schet, 
                    # f'data.ВидСубконто{dtkt}1.Представление': 'Банковские счета'
                }
            }, {
                '$addFields': {
                    'dateOnly': {
                        '$dateTrunc': {
                            'date': '$date_doc_monga', 
                            'unit': 'day'
                        }
                    }
                }
            }, {
                '$group': {
                    '_id': {
                        'date': '$dateOnly', 
                        # 'name': f'$data.Субконто{dtkt}1.Представление', 
                        # 'uid': f'$data.Субконто{dtkt}1.Ссылка'
                    }, 
                    'Сумма': {
                        '$sum': '$data.Сумма'
                    }
                }
            }, {
                '$project': {
                    '_id': 0, 
                    'date': '$_id.date', 
                    # 'name': '$_id.name', 
                    'uid': uid, 
                    'Сумма': 1
                }
            }, {
                '$sort': {
                    'date': 1
                }
            }
        ]
        
        return list(coll_raw_js.aggregate(aggr))

    oborot_dt = []
    oborot_kt = []

    # 51 счет
    oborot_dt += oborot_1c({"dtkt" : "Дт", "schet" : "51", "next_month" : next_month}, coll_raw_js)
    oborot_kt += oborot_1c({"dtkt" : "Кт", "schet" : "51", "next_month" : next_month}, coll_raw_js)
    # sp_balans += calc_daily_balance(sp_shet51_dt_db,sp_shet51_kt_db,sp_korr_summ, report_context)

    # 55 счет
    sp_shet55_dt_db = oborot_1c({"dtkt" : "Дт", "schet" : "55", "next_month" : next_month}, coll_raw_js)
    sp_shet55_kt_db = oborot_1c({"dtkt" : "Кт", "schet" : "55", "next_month" : next_month}, coll_raw_js)

    for item in sp_shet55_dt_db:
        if item['uid'] == '00000000-0000-0000-0000-000000000000':
            item.update({
                'uid': 'shet_55',
                })
            
    for item in sp_shet55_kt_db:
        if item['uid'] == '00000000-0000-0000-0000-000000000000':
            item.update({
                'uid': 'shet_55',
                })

    oborot_dt += sp_shet55_dt_db
    oborot_kt += sp_shet55_kt_db
    # sp_balans += calc_daily_balance(sp_shet55_dt_db,sp_shet55_kt_db,sp_korr_summ, report_context)
    
    # kassa_org
    oborot_dt += oborot_1c_kassa({"dtkt" : "Дт", "schet" : "50.01", 'uid' : 'kassa_org', "next_month" : next_month})
    oborot_kt += oborot_1c_kassa({"dtkt" : "Кт", "schet" : "50.01", 'uid' : 'kassa_org', "next_month" : next_month})
    # sp_balans += calc_daily_balance(sp_kassa_org_dt_db, sp_kassa_org_kt_db, sp_korr_summ, report_context)    

    # kassa_oper
    oborot_dt += oborot_1c_kassa({"dtkt" : "Дт", "schet" : "50.02", 'uid' : 'kassa_oper', "next_month" : next_month})
    oborot_kt += oborot_1c_kassa({"dtkt" : "Кт", "schet" : "50.02", 'uid' : 'kassa_oper', "next_month" : next_month})
    # sp_balans += calc_daily_balance(sp_kassa_oper_dt_db, sp_kassa_oper_kt_db, sp_korr_summ, report_context)

    # kassa
    oborot_dt += oborot_kassa({"dtkt" : "Дт", "next_month" : next_month}, coll_reestr_provodki)
    oborot_kt += oborot_kassa({"dtkt" : "Кт", "next_month" : next_month}, coll_reestr_provodki)


    sp_balans = calc_daily_balance(
        oborot_dt,
        oborot_kt,
        report_context,
    )

    RESULT_COLUMNS = [
        "date",
        "uid",
        "start_balance",
        "dt",
        "kt",
        "summa_balance",
        "type",
        "shet",
        "report_user_id",
        "report_run_id",
    ]

    result_df = pd.DataFrame(
        sp_balans,
        columns=RESULT_COLUMNS
    )



    # ============================================================
    # ФИЛЬТРАЦИЯ RESULT_DF
    # ============================================================

    # Ожидаемые filters:
    #
    # filters = {
    #     "period": "2026-07-01",          # месяц целиком
    #     "period_na_date": "2026-07-04",  # состояние на дату
    #     "ё": ["51_1", "51_2"],
    #     "type": ["bank"],
    #     "shet": ["55"],
    # }
    #
    # Если есть и period, и period_na_date -> приоритет у period


    filter_period = filters.get("period")
    filter_period_na_date = filters.get("period_na_date")

    filter_uid = filters.get("uid") or []
    filter_type = filters.get("type") or []
    # filter_shet = filters.get("shet") or []


    filtered_df = result_df.copy()

    # date гарантированно приводим к datetime
    filtered_df["date"] = pd.to_datetime(
        filtered_df["date"]
    ).dt.normalize()


    # ------------------------------------------------------------
    # 1. Дополнительные фильтры uid / type
    # ------------------------------------------------------------

    if filter_uid:
        filtered_df = filtered_df[
            filtered_df["uid"].isin(filter_uid)
        ]


    if filter_type:
        filtered_df = filtered_df[
            filtered_df["type"].isin(filter_type)
        ]
        
    # if filter_shet:
    #     filtered_df = filtered_df[
    #         filtered_df["shet"].isin(filter_shet)
    #     ]


    # ------------------------------------------------------------
    # 2. period имеет приоритет
    # ------------------------------------------------------------

    if filter_period:

        # Например:
        # period = "2026-07-01"
        #
        # Берем весь июль:
        # >= 2026-07-01
        # <  2026-08-01

        period_date = pd.to_datetime(
            filter_period
        ).normalize()

        month_start = period_date.replace(day=1)

        next_month = month_start + pd.offsets.MonthBegin(1)

        final_df = filtered_df[
            (filtered_df["date"] >= month_start)
            &
            (filtered_df["date"] < next_month)
        ].copy()

        final_df = (
            final_df
            .sort_values(["date", "uid"])
            .reset_index(drop=True)
        )


    # ------------------------------------------------------------
    # 3. Если period нет — используем period_na_date
    # ------------------------------------------------------------

    elif filter_period_na_date:

        target_date = pd.to_datetime(
            filter_period_na_date
        ).normalize()

        # Только данные на указанную дату или раньше
        filtered_df = filtered_df[
            filtered_df["date"] <= target_date
        ].copy()


        if not filtered_df.empty:

            # ----------------------------------------------------
            # Для каждого uid берем последнюю запись
            # date <= period_na_date
            #
            # Если есть запись точно на дату — будет взята она.
            # Если нет — ближайшая предыдущая.
            # ----------------------------------------------------

            final_df = (
                filtered_df
                .sort_values(["uid", "date"])
                .groupby("uid", as_index=False)
                .tail(1)
                .sort_values(["uid"])
                .reset_index(drop=True)
            )

        else:
            final_df = filtered_df.copy()


    # ------------------------------------------------------------
    # На случай, если выше логика изменится и обе даты будут пустыми
    # ------------------------------------------------------------

    else:
        final_df = filtered_df.copy()


    # ============================================================
    # ПОДГОТОВКА К MONGODB
    # ============================================================

    if not final_df.empty:

        final_df["date"] = final_df["date"].apply(
            lambda x: x.to_pydatetime()
            if isinstance(x, pd.Timestamp)
            else x
        )

        # NaN / NaT -> None
        final_df = final_df.astype(object).where(
            pd.notnull(final_df),
            None
        )

        data_to_insert = final_df.to_dict("records")

    else:
        data_to_insert = []


    # ============================================================
    # ЗАПИСЬ
    # ============================================================

    if data_to_insert:
        report_context["collection"].insert_many(data_to_insert)
        
