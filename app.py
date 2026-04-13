import streamlit as st
from datetime import datetime, timedelta
import pandas as pd
import io
import math

# ------------------------------
# 一、全局核心配置
# ------------------------------
# 制程配置
PROCESS_CONFIG = {
    "SMT": {"default_uph": 1200, "default_lead_time": 3, "default_work_hours": 12, "desc": "贴片制程"},
    "预组": {"default_uph": 600, "default_lead_time": 2, "default_work_hours": 10, "desc": "预组装制程"},
    "组装": {"default_uph": 400, "default_lead_time": 2, "default_work_hours": 10, "desc": "整机组装制程"},
    "二测": {"default_uph": 800, "default_lead_time": 1, "default_work_hours": 10, "desc": "二次测试制程"},
    "包装": {"default_uph": 1500, "default_lead_time": 1, "default_work_hours": 10, "desc": "成品包装制程"}
}

# 爬坡斜率数据（DAY1到DAYn，产能从低到高递增）
RAMP_DATA = {
    "高端机": {
        "100%新人": [10, 20, 30, 40, 50, 60, 65, 70, 75, 80, 85, 90, 95, 95, 100],
        "50%新人":  [15, 25, 35, 45, 55, 65, 75, 80, 85, 90, 95, 100],
        "0%新人":   [20, 30, 40, 50, 60, 70, 80, 90, 95, 100]
    },
    "中端机": {
        "100%新人": [10, 20, 30, 40, 50, 60, 70, 80, 85, 90, 95, 100],
        "50%新人":  [15, 30, 40, 50, 60, 70, 80, 90, 100],
        "0%新人":   [20, 40, 60, 70, 80, 90, 100]
    },
    "低端机": {
        "100%新人": [20, 30, 40, 50, 60, 70, 80, 90, 95, 100],
        "50%新人":  [30, 50, 70, 80, 85, 90, 95, 100],
        "0%新人":   [40, 60, 80, 90, 95, 100]
    }
}

# ------------------------------
# 二、核心工具函数
# ------------------------------
def is_workday(check_date, exclude_sunday, custom_holidays, swap_days):
    holiday_set = set(pd.to_datetime(custom_holidays).date) if custom_holidays else set()
    swap_map = {}
    for swap in swap_days:
        if swap['original'] and swap['target']:
            swap_map[swap['original']] = swap['target']
            swap_map[swap['target']] = swap['original']
    actual_date = swap_map.get(check_date, check_date)
    
    if exclude_sunday and actual_date.weekday() == 6:
        return False
    if actual_date in holiday_set:
        return False
    return True

def generate_full_date_list(start_date, end_date):
    date_list = []
    current_date = start_date
    while current_date <= end_date:
        date_list.append(current_date)
        current_date += timedelta(days=1)
    return date_list

def get_previous_workday(base_date, days_to_go_back, exclude_sunday, custom_holidays, swap_days):
    """从基准日期往前数N个工作日，返回目标日期"""
    current_date = base_date
    count = 0
    while count < days_to_go_back:
        current_date -= timedelta(days=1)
        if is_workday(current_date, exclude_sunday, custom_holidays, swap_days):
            count += 1
    return current_date

# ------------------------------
# 三、核心排产引擎（倒排产逻辑完全修正）
# ------------------------------
def schedule_engine(
    process_name,
    total_demand, initial_stock, special_occupy,
    uph_base, work_hours, existing_shift_count,
    schedule_mode, schedule_start_date, demand_end_date, lead_time_days,
    exclude_sunday, custom_holidays, swap_days,
    selected_model, new_human_ratio, no_reduction_mode
):
    # 净需求公式：总需求 - 期初 + 特殊占用
    net_demand = max(total_demand - initial_stock + special_occupy, 0)
    single_shift_daily = uph_base * work_hours
    
    if net_demand == 0:
        return pd.DataFrame(), "净需求为0，无需排产", "", net_demand, 0, single_shift_daily, 0

    # 生成完整日期列表（自然日顺序，从早到晚，表格从左到右）
    full_date_list = generate_full_date_list(schedule_start_date, demand_end_date)
    total_days = len(full_date_list)
    if total_days == 0:
        return pd.DataFrame(), "错误：目标日期范围内无有效日期", "", net_demand, 0, single_shift_daily, 0

    # 预计算每个日期的工作日属性、索引映射
    date_workday_flag = [is_workday(d, exclude_sunday, custom_holidays, swap_days) for d in full_date_list]
    date_to_idx = {d: i for i, d in enumerate(full_date_list)}
    total_workdays = sum(date_workday_flag)
    if total_workdays == 0:
        return pd.DataFrame(), "错误：所选日期范围内无可用工作日", "", net_demand, 0, single_shift_daily, 0
    
    # 产能基础计算
    capacity_1_shift = total_workdays * single_shift_daily
    total_exist_capacity = capacity_1_shift * existing_shift_count
    demand_gap = net_demand - total_exist_capacity
    small_gap_threshold = 2 * single_shift_daily

    # ============================
    # 第一步：初始化老班组（正排逻辑，不受倒排模式影响）
    # ============================
    shifts_production = []
    run_mode = ""
    for i in range(existing_shift_count):
        if no_reduction_mode:
            # 仅增加加班不调减：老班组工作日全满产
            init_daily = [single_shift_daily if flag else "" for flag in date_workday_flag]
        else:
            # 正常模式：初始化为当日放空，后续按需填充
            init_daily = ["当日放空" if flag else "" for flag in date_workday_flag]
        shifts_production.append({
            "name": f"班组{i+1}(老班组)",
            "daily_prod": init_daily
        })

    # ============================
    # 第二步：老班组排产逻辑（正排，和模式无关）
    # ============================
    if demand_gap <= 0:
        # 产能过剩场景
        if no_reduction_mode:
            run_mode = "正排模式 | 仅增加加班不调减"
            message = f"⚠️ 产能过剩（现有产能{total_exist_capacity:,}，净需求{net_demand:,}），因开启「仅增加加班不调减」，老班组保持满产"
        else:
            run_mode = "正排模式 | 减少班组模式（产能过剩）"
            remaining_demand = net_demand
            # 重置老班组为当日放空
            for i in range(existing_shift_count):
                shifts_production[i]["daily_prod"] = ["当日放空" if flag else "" for flag in date_workday_flag]
            
            # 班组1优先正排满产
            for day_idx in range(total_days):
                if remaining_demand <= 0: break
                if date_workday_flag[day_idx]:
                    prod = min(single_shift_daily, remaining_demand)
                    shifts_production[0]["daily_prod"][day_idx] = prod
                    remaining_demand -= prod
            
            # 班组2补缺口
            if remaining_demand > 0 and existing_shift_count >= 2:
                for day_idx in range(total_days):
                    if remaining_demand <= 0: break
                    if date_workday_flag[day_idx]:
                        prod = min(single_shift_daily, remaining_demand)
                        shifts_production[1]["daily_prod"][day_idx] = prod
                        remaining_demand -= prod
            message = f"✅ 排产完成 | {run_mode} | 产能过剩，已调减班组"

    # ============================
    # 第三步：产能不足，新增班组场景（正排/倒排逻辑核心区分在这里）
    # ============================
    else:
        if demand_gap <= small_gap_threshold:
            return pd.DataFrame(), f"⚠️ 产能缺口仅 {round(demand_gap / single_shift_daily,1)} 天工作量，建议通过调班/加班解决，不建议新增班组", "small_gap", net_demand, total_workdays, single_shift_daily, total_exist_capacity

        remaining_demand = net_demand
        # 先拉满所有老班组（正排）
        if not no_reduction_mode:
            for shift_idx in range(existing_shift_count):
                for day_idx in range(total_days):
                    if remaining_demand <= 0: break
                    if date_workday_flag[day_idx]:
                        prod = min(single_shift_daily, remaining_demand)
                        shifts_production[shift_idx]["daily_prod"][day_idx] = prod
                        remaining_demand -= prod
        else:
            # 仅增加加班不调减：老班组已经满产，直接扣减
            remaining_demand = net_demand - total_exist_capacity

        # 获取爬坡曲线
        ramp_curve = RAMP_DATA[selected_model][new_human_ratio]
        ramp_days_total = len(ramp_curve)
        avg_ramp_rate = sum(ramp_curve) / len(ramp_curve) / 100.0
        new_shift_capacity = capacity_1_shift * avg_ramp_rate
        new_shifts_needed = math.ceil(remaining_demand / new_shift_capacity)

        # 初始化新增班组
        for i in range(new_shifts_needed):
            init_daily = ["当日放空" if flag else "" for flag in date_workday_flag]
            shifts_production.append({
                "name": f"班组{existing_shift_count + i + 1}(新班组)",
                "daily_prod": init_daily
            })

        # ==============================================
        # 【核心修正】正排/倒排模式区分，仅作用于新增班组
        # ==============================================
        if schedule_mode == "正排产（从开始日期往后排）":
            run_mode = "正排产模式 | 新增班组模式（产能不足）"
            # 正排逻辑：从开始日期往后，DAY1→DAYn，产能递增
            for shift_idx in range(existing_shift_count, len(shifts_production)):
                if remaining_demand <= 0: break
                ramp_day_counter = 0
                for day_idx in range(total_days):
                    if remaining_demand <= 0: break
                    if date_workday_flag[day_idx]:
                        # 爬坡比例：DAY1对应curve[0]，DAYn对应curve[-1]
                        current_rate = ramp_curve[ramp_day_counter] / 100.0 if ramp_day_counter < ramp_days_total else 1.0
                        prod = int(single_shift_daily * current_rate)
                        prod = min(prod, remaining_demand)
                        shifts_production[shift_idx]["daily_prod"][day_idx] = prod
                        remaining_demand -= prod
                        ramp_day_counter += 1

        else:
            # 【修正后的倒排产逻辑】仅作用于新增班组，爬坡递增，截止日前爬满100%
            run_mode = "倒排产模式 | 新增班组模式（产能不足）"
            # 1. 计算爬坡完成基准日：需求截止日往前推Lead Time个工作日，必须达到100%
            ramp_finish_date = get_previous_workday(demand_end_date, lead_time_days, exclude_sunday, custom_holidays, swap_days)
            # 2. 从基准日往前倒推，找到爬坡开始日期（倒推ramp_days_total个工作日）
            ramp_start_date = get_previous_workday(ramp_finish_date, ramp_days_total - 1, exclude_sunday, custom_holidays, swap_days)
            
            # 3. 生成爬坡日期序列（从早到晚，对应DAY1到DAYn）
            ramp_date_list = []
            current_date = ramp_start_date
            while len(ramp_date_list) < ramp_days_total and current_date <= ramp_finish_date:
                if is_workday(current_date, exclude_sunday, custom_holidays, swap_days):
                    ramp_date_list.append(current_date)
                current_date += timedelta(days=1)
            
            # 4. 给每个新班组排产：日期从早到晚，产能从低到高递增
            for shift_idx in range(existing_shift_count, len(shifts_production)):
                if remaining_demand <= 0: break
                # 按爬坡日期序列，匹配对应的产能比例
                for ramp_day_idx, ramp_date in enumerate(ramp_date_list):
                    if remaining_demand <= 0: break
                    if ramp_date not in date_to_idx:
                        continue
                    day_idx = date_to_idx[ramp_date]
                    # 爬坡比例：ramp_day_idx=0→DAY1→curve[0]，ramp_day_idx=-1→DAYn→curve[-1]
                    current_rate = ramp_curve[ramp_day_idx] / 100.0
                    prod = int(single_shift_daily * current_rate)
                    prod = min(prod, remaining_demand)
                    shifts_production[shift_idx]["daily_prod"][day_idx] = prod
                    remaining_demand -= prod
                
                # 爬坡完成后，剩余工作日全满产
                if remaining_demand > 0:
                    for day_idx in range(total_days):
                        if remaining_demand <= 0: break
                        current_date = full_date_list[day_idx]
                        if current_date > ramp_finish_date and date_workday_flag[day_idx]:
                            prod = min(single_shift_daily, remaining_demand)
                            shifts_production[shift_idx]["daily_prod"][day_idx] = prod
                            remaining_demand -= prod

        message = f"✅ 排产完成 | {run_mode} | 启用班组总数：{len(shifts_production)}个 | 爬坡完成基准日：{ramp_finish_date.month}月{ramp_finish_date.day}日" if schedule_mode == "倒排产（从截止日期往前推）" else f"✅ 排产完成 | {run_mode} | 启用班组总数：{len(shifts_production)}个"

    # ============================
    # 统计行计算（按自然日期顺序）
    # ============================
    daily_total = [0] * total_days
    for day_idx in range(total_days):
        day_sum = 0
        for shift in shifts_production:
            val = shift["daily_prod"][day_idx]
            if isinstance(val, (int, float)):
                day_sum += val
        daily_total[day_idx] = day_sum

    # 累计产量
    cumulative_row = [initial_stock]
    current_cum = initial_stock
    for val in daily_total:
        current_cum += val
        cumulative_row.append(current_cum)

    # 成品转化累计
    convert_row = [""]
    workday_counter = 0
    convert_cum = 0
    for day_idx in range(total_days):
        if date_workday_flag[day_idx]:
            workday_counter += 1
        if workday_counter > lead_time_days:
            convert_cum += daily_total[day_idx - lead_time_days]
            convert_row.append(convert_cum)
        else:
            convert_row.append("")

    # 构建输出表格
    columns = ["班组/指标", "期初数据"]
    for d in full_date_list:
        week_name = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][d.weekday()]
        columns.append(f"{d.month}月{d.day}日\n{week_name}")

    rows = []
    for shift in shifts_production:
        rows.append([shift["name"], ""] + shift["daily_prod"])
    rows.append(["累计产量", initial_stock] + cumulative_row[1:])
    rows.append(["成品转化累计", ""] + convert_row[1:])

    schedule_df = pd.DataFrame(rows, columns=columns)
    return schedule_df, message, run_mode, net_demand, total_workdays, single_shift_daily, total_exist_capacity

# ------------------------------
# 四、页面配置
# ------------------------------
st.set_page_config(page_title="智能排产系统", page_icon="", layout="wide")
st.title("智能排产系统")
st.divider()

# 初始化Session State
if 'swap_days' not in st.session_state:
    st.session_state.swap_days = []

# ------------------------------
# 制程选择
# ------------------------------
st.subheader("选择生产制程")
selected_process = st.selectbox(
    "请选择要排产的制程",
    options=list(PROCESS_CONFIG.keys()),
    index=2,
    format_func=lambda x: f"{x} - {PROCESS_CONFIG[x]['desc']}"
)
current_process_config = PROCESS_CONFIG[selected_process]
st.divider()

# ------------------------------
# 核心参数配置
# ------------------------------
st.subheader(f"【{selected_process}】制程核心参数配置")
col1, col2, col3 = st.columns(3)
with col1:
    total_demand = st.number_input("总需求量", min_value=0, value=160000, step=1000)
    initial_stock = st.number_input("期初库存", min_value=0, value=6000, step=1000)
    special_occupy = st.number_input("特殊占用", min_value=0, value=0, step=100, help="额外增加的需求，净需求=总需求-期初库存+特殊占用")
with col2:
    existing_shift_count = st.number_input("现有老班组数量", min_value=1, max_value=10, value=3)
    schedule_mode = st.radio(
        "排产模式",
        ["正排产（从开始日期往后排）", "倒排产（从截止日期往前推）"],
        horizontal=True,
        help="倒排产仅作用于新增班组，保证需求截止日前完成爬坡达到100%产能"
    )
    schedule_start_date = st.date_input("排产开始日期", value=datetime(2026,4,1).date())
    demand_end_date = st.date_input("需求截止日期", value=datetime(2026,4,30).date())
with col3:
    lead_time_days = st.number_input(
        "成品转化Lead Time(工作日)",
        min_value=0,
        value=current_process_config['default_lead_time'],
        help="倒排产时，会从截止日期往前推这么多工作日，作为新班组爬坡完成的基准日"
    )
    uph_base = st.number_input(
        "单班组UPH",
        min_value=0,
        value=current_process_config['default_uph']
    )
    work_hours = st.number_input(
        "单班组单日工时",
        min_value=1,
        max_value=24,
        value=current_process_config['default_work_hours']
    )
    no_reduction_mode = st.checkbox("仅增加加班不调减（产能过剩时老班组保持满产）", value=False)
    st.caption(f"单班组单日满产产量：{uph_base * work_hours}")

st.divider()

# ------------------------------
# 业务规则配置
# ------------------------------
st.subheader("业务规则配置")
col1, col2 = st.columns(2)
with col1:
    st.markdown("### 爬坡规则配置")
    selected_model = st.selectbox("选择机型", options=list(RAMP_DATA.keys()), index=0)
    new_human_ratio = st.selectbox("选择新人占比（仅新增班组适用）", options=list(RAMP_DATA[selected_model].keys()), index=0)
    
    st.markdown("#### 当前爬坡规则明细（DAY1→DAYn 产能递增）")
    current_ramp_curve = RAMP_DATA[selected_model][new_human_ratio]
    ramp_df = pd.DataFrame({
        "爬坡天数": [f"DAY{i+1}" for i in range(len(current_ramp_curve))],
        "产能比例": [f"{x}%" for x in current_ramp_curve]
    }).T
    st.dataframe(ramp_df, use_container_width=True, hide_index=True)
    st.caption(f"爬坡总天数：{len(current_ramp_curve)}天 | 平均生产效率：{int(sum(current_ramp_curve)/len(current_ramp_curve))}%")

with col2:
    st.markdown("### 工作日规则配置")
    exclude_sunday = st.checkbox("周日自动休息不排产", value=True)
    custom_holidays = st.date_input("自定义节假日（多选）", value=[], help="按住Ctrl多选，这些日期不排产")
    
    with st.expander("调班/日期对调设置"):
        s_col1, s_col2 = st.columns(2)
        with s_col1:
            swap_original = st.date_input("原日期")
        with s_col2:
            swap_target = st.date_input("调班后日期")
        if st.button("添加调班规则"):
            st.session_state.swap_days.append({'original': swap_original, 'target': swap_target})
            st.success("调班规则已添加")
    
    if st.session_state.swap_days:
        st.markdown("**当前已添加的调班规则：**")
        for i, swap in enumerate(st.session_state.swap_days):
            st.write(f"{i+1}. {swap['original']} ↔ {swap['target']}")
        if st.button("清空调班规则"):
            st.session_state.swap_days = []
            st.experimental_rerun()

st.divider()

# ------------------------------
# 排产执行
# ------------------------------
st.subheader("排产结果")
if st.button(f"开始【{selected_process}】制程排产", type="primary", use_container_width=True):
    schedule_df, message, mode, net_demand, total_workdays, single_shift_daily, total_exist_capacity = schedule_engine(
        process_name=selected_process,
        total_demand=total_demand,
        initial_stock=initial_stock,
        special_occupy=special_occupy,
        uph_base=uph_base,
        work_hours=work_hours,
        existing_shift_count=existing_shift_count,
        schedule_mode=schedule_mode,
        schedule_start_date=schedule_start_date,
        demand_end_date=demand_end_date,
        lead_time_days=lead_time_days,
        exclude_sunday=exclude_sunday,
        custom_holidays=custom_holidays,
        swap_days=st.session_state.swap_days,
        selected_model=selected_model,
        new_human_ratio=new_human_ratio,
        no_reduction_mode=no_reduction_mode
    )
    
    # 核心数据展示
    st.info(f"📊 核心计算结果：总需求 {total_demand:,} | 期初库存 {initial_stock:,} | 特殊占用 {special_occupy:,} | 最终净需求 {net_demand:,} | 现有班组总产能 {total_exist_capacity:,}")
    
    if mode == "small_gap":
        st.warning(message)
    elif "错误" in message:
        st.error(message)
    else:
        if "⚠️" in message:
            st.warning(message)
        else:
            st.success(message)
        st.dataframe(schedule_df, use_container_width=True, height=500)
        
        # Excel导出
        buffer = io.BytesIO()
        with pd.ExcelWriter(buffer, engine='openpyxl') as writer:
            schedule_df.to_excel(writer, sheet_name=f'{selected_process}排产表', index=False)
        st.download_button(
            label=f"下载【{selected_process}】制程排产表Excel",
            data=buffer.getvalue(),
            file_name=f"{selected_process}制程_智能排产计划表_{datetime.now().strftime('%Y%m%d%H%M')}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=False
        )