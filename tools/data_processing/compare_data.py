import pandas as pd
import numpy as np
from datetime import datetime

# 文件名配置
TXT_FILE = 'ADS1299.TXT'
CSV_FILE = 'ads1299_data_20250618_222658.csv'

def load_data_files():
    """加载两个数据文件"""
    print("正在加载数据文件...")
    
    # 加载TXT文件
    try:
        df_txt = pd.read_csv(TXT_FILE)
        print(f"成功加载 {TXT_FILE}，共 {len(df_txt)} 行数据")
    except Exception as e:
        print(f"加载 {TXT_FILE} 失败: {e}")
        return None, None
    
    # 加载CSV文件
    try:
        df_csv = pd.read_csv(CSV_FILE)
        print(f"成功加载 {CSV_FILE}，共 {len(df_csv)} 行数据")
    except Exception as e:
        print(f"加载 {CSV_FILE} 失败: {e}")
        return None, None

    return df_txt, df_csv

def analyze_timestamp_intervals(df, file_name, threshold=0.002):
    """分析单个文件的时间戳间距"""
    print(f"\n分析 {file_name} 的时间戳间距...")
    
    timestamps = df['timestamp'].values
    intervals = np.diff(timestamps)  # 计算相邻时间戳之间的间距
    
    # 统计超过阈值的间距
    large_intervals = intervals[intervals > threshold]
    error_count = len(large_intervals)
    
    # 找到最大间隔及其位置
    max_interval = np.max(intervals)
    max_interval_index = np.argmax(intervals)
    
    print(f"  - 总共有 {len(intervals)} 个时间间隔")
    print(f"  - 平均间隔: {np.mean(intervals):.6f} 秒")
    print(f"  - 最小间隔: {np.min(intervals):.6f} 秒")
    print(f"  - 最大间隔: {max_interval:.6f} 秒")
    print(f"  - 间距大于 {threshold} 秒的错误数目: {error_count}")
    
    if error_count > 0:
        print(f"  - 错误间距范围: {np.min(large_intervals):.6f} - {np.max(large_intervals):.6f} 秒")
        print(f"  - 平均错误间距: {np.mean(large_intervals):.6f} 秒")
    
    # 打印误差最大的一行信息
    if max_interval > threshold:
        print(f"  - 误差最大的间隔位置: 第 {max_interval_index + 1} 行到第 {max_interval_index + 2} 行之间")
        print(f"    前一行时间戳: {timestamps[max_interval_index]:.6f}")
        print(f"    后一行时间戳: {timestamps[max_interval_index + 1]:.6f}")
        print(f"    间距误差: {max_interval:.6f} 秒 (超出阈值 {max_interval - threshold:.6f} 秒)")
        
        # 显示相关数据行的详细信息
        if max_interval_index < len(df):
            prev_row = df.iloc[max_interval_index]
            next_row = df.iloc[max_interval_index + 1]
            print(f"    前一行数据: timestamp={prev_row['timestamp']:.6f}, ch1={prev_row['ch1']}, ch2={prev_row['ch2']}")
            print(f"    后一行数据: timestamp={next_row['timestamp']:.6f}, ch1={next_row['ch1']}, ch2={next_row['ch2']}")
    
    return {
        'total_intervals': len(intervals),
        'error_count': error_count,
        'mean_interval': np.mean(intervals),
        'min_interval': np.min(intervals),
        'max_interval': max_interval,
        'max_interval_index': max_interval_index,
        'large_intervals': large_intervals
    }

def compare_channels(df_txt, df_csv, tolerance=1e-6):
    """对比两个数据文件中相同时间戳下的ch1-ch8数值"""
    print("\n开始对比数据...")
    
    # 通道列名
    channels = ['ch1', 'ch2', 'ch3', 'ch4', 'ch5', 'ch6', 'ch7', 'ch8']
    
    # 对时间戳进行四舍五入，处理浮点数精度问题
    df_txt_rounded = df_txt.copy()
    df_csv_rounded = df_csv.copy()
    df_txt_rounded['timestamp_rounded'] = df_txt_rounded['timestamp'].round(6)
    df_csv_rounded['timestamp_rounded'] = df_csv_rounded['timestamp'].round(6)
    
    # 找到共同的时间戳
    common_timestamps = set(df_txt_rounded['timestamp_rounded']).intersection(
        set(df_csv_rounded['timestamp_rounded'])
    )
    
    print(f"找到 {len(common_timestamps)} 个共同的时间戳")
    
    if len(common_timestamps) == 0:
        print("警告：没有找到共同的时间戳！")
        print("TXT文件时间戳范围:", df_txt['timestamp'].min(), "-", df_txt['timestamp'].max())
        print("CSV文件时间戳范围:", df_csv['timestamp'].min(), "-", df_csv['timestamp'].max())
        return
    
    # 对比结果统计
    comparison_results = {
        'total_compared': 0,
        'identical_matches': 0,
        'differences': [],
        'channel_stats': {ch: {'matches': 0, 'differences': 0} for ch in channels}
    }
    
    # 对每个共同时间戳进行对比
    for timestamp in sorted(common_timestamps):
        # 获取对应时间戳的数据
        txt_data = df_txt_rounded[df_txt_rounded['timestamp_rounded'] == timestamp]
        csv_data = df_csv_rounded[df_csv_rounded['timestamp_rounded'] == timestamp]
        
        # 如果有多行数据，取第一行
        if len(txt_data) > 0 and len(csv_data) > 0:
            txt_row = txt_data.iloc[0]
            csv_row = csv_data.iloc[0]
            
            comparison_results['total_compared'] += 1
            row_identical = True
            
            # 对比每个通道
            for channel in channels:
                txt_value = txt_row[channel]
                csv_value = csv_row[channel]
                
                # 检查数值是否相同（考虑容差）
                if abs(txt_value - csv_value) <= tolerance:
                    comparison_results['channel_stats'][channel]['matches'] += 1
                else:
                    comparison_results['channel_stats'][channel]['differences'] += 1
                    row_identical = False
                    comparison_results['differences'].append({
                        'timestamp': timestamp,
                        'channel': channel,
                        'txt_value': txt_value,
                        'csv_value': csv_value,
                        'difference': abs(txt_value - csv_value)
                    })
            
            if row_identical:
                comparison_results['identical_matches'] += 1
    
    return comparison_results

def print_comparison_report(results):
    """打印对比报告"""
    if not results:
        return
    
    print("\n" + "="*60)
    print("                    对比报告")
    print("="*60)
    
    print(f"总共对比的时间戳数量: {results['total_compared']}")
    print(f"完全一致的记录数量: {results['identical_matches']}")
    print(f"一致性比例: {results['identical_matches']/results['total_compared']*100:.2f}%")
    
    print("\n各通道对比统计:")
    print("-" * 50)
    for channel, stats in results['channel_stats'].items():
        total = stats['matches'] + stats['differences']
        if total > 0:
            match_rate = stats['matches'] / total * 100
            print(f"{channel}: {stats['matches']}/{total} 匹配 ({match_rate:.2f}%)")
    
    # 显示前10个差异（如果有的话）
    if results['differences']:
        print(f"\n前10个差异记录 (共{len(results['differences'])}个差异):")
        print("-" * 80)
        print(f"{'时间戳':<15} {'通道':<6} {'TXT值':<15} {'CSV值':<15} {'差值':<15}")
        print("-" * 80)
        
        for i, diff in enumerate(results['differences'][:10]):
            print(f"{diff['timestamp']:<15.6f} {diff['channel']:<6} "
                  f"{diff['txt_value']:<15} {diff['csv_value']:<15} "
                  f"{diff['difference']:<15.2f}")
    
    print("\n" + "="*60)

def main():
    """主函数"""
    print("ADS1299数据对比工具")
    print("=" * 40)
    
    # 加载数据
    df_txt, df_csv = load_data_files()
    if df_txt is None or df_csv is None:
        return
    
    # 显示数据基本信息
    print(f"\nTXT文件数据概览:")
    print(f"  - 列名: {list(df_txt.columns)}")
    print(f"  - 时间戳范围: {df_txt['timestamp'].min():.6f} - {df_txt['timestamp'].max():.6f}")
    
    print(f"\nCSV文件数据概览:")
    print(f"  - 列名: {list(df_csv.columns)}")
    print(f"  - 时间戳范围: {df_csv['timestamp'].min():.6f} - {df_csv['timestamp'].max():.6f}")
    
    # 分析时间戳间距
    print("\n" + "="*60)
    print("                时间戳间距分析")
    print("="*60)
    
    txt_interval_analysis = analyze_timestamp_intervals(df_txt, TXT_FILE)
    csv_interval_analysis = analyze_timestamp_intervals(df_csv, CSV_FILE)
    
    # 汇总时间戳错误
    total_txt_errors = txt_interval_analysis['error_count']
    total_csv_errors = csv_interval_analysis['error_count']
    
    print(f"\n时间戳间距错误汇总:")
    print(f"  - {TXT_FILE}: {total_txt_errors} 个错误")
    print(f"  - {CSV_FILE}: {total_csv_errors} 个错误")
    print(f"  - 总错误数目: {total_txt_errors + total_csv_errors}")
    
    # 进行通道数据对比
    print("\n" + "="*60)
    print("                通道数据对比")
    print("="*60)
    results = compare_channels(df_txt, df_csv)
    
    # 打印报告
    print_comparison_report(results)
    
    # 保存详细结果到文件
    if results and results['differences']:
        output_file = f"comparison_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        diff_df = pd.DataFrame(results['differences'])
        diff_df.to_csv(output_file, index=False, encoding='utf-8-sig')
        print(f"\n详细差异报告已保存到: {output_file}")

if __name__ == "__main__":
    main() 