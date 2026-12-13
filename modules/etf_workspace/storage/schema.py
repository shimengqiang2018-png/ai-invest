"""Schema v1: portable logical names, explicit Chinese table/column documentation."""
SCHEMA_VERSION = 1
# SQL types belong to the SQLite adapter; money is decimal text, never SQLite float.
TABLES = {
 'db_metadata':('数据库迁移版本及初始化状态',[('key','TEXT PRIMARY KEY','元数据键'),('value','TEXT NOT NULL','元数据值')]),
 'schema_comments':('可查询的表及字段注释；SQLite无原生COMMENT ON支持',[('table_name','TEXT NOT NULL','表名'),('column_name','TEXT NOT NULL','字段名；空字符串表示表注释'),('comment','TEXT NOT NULL','中文注释说明')]),
 'documents':('原子业务文档及完整分析证据；路径为运行目录内逻辑键',[('document_key','TEXT PRIMARY KEY','运行目录相对逻辑键，不含密钥'),('kind','TEXT NOT NULL','文档类别'),('updated_at','TEXT NOT NULL','入库时间，UTC ISO8601'),('payload_json','TEXT NOT NULL','完整JSON文档，作为业务恢复依据')]),
 'plans':('每日每标的交易计划；保留版本与模型分析依据',[('plan_id','TEXT PRIMARY KEY','日期_市场代码，唯一计划编号'),('plan_date','TEXT NOT NULL','计划生效交易日'),('symbol','TEXT NOT NULL','交易代码'),('status','TEXT NOT NULL','草稿/已发布/归档'),('revision','INTEGER NOT NULL','计划乐观锁版本'),('context_key','TEXT NOT NULL','账本命名空间，legacy表示迁移前根账本'),('analysis_id','TEXT','盘前分析运行编号'),('updated_at','TEXT NOT NULL','计划更新时间'),('payload_json','TEXT NOT NULL','完整计划、配置、依据与历史版本')]),
 'account_snapshots':('人工确认的真实账户快照；版本不可混同为券商实时同步',[('revision','INTEGER PRIMARY KEY','账户快照版本'),('confirmed_at','TEXT NOT NULL','用户确认快照时间'),('cash','TEXT NOT NULL','确认可用现金，十进制元'),('other_assets','TEXT NOT NULL','其他资产，不能当作可买入现金'),('initial_capital','TEXT NOT NULL','组合风险基准本金'),('max_loss_fraction','TEXT NOT NULL','最大允许亏损比例'),('payload_json','TEXT NOT NULL','快照及已计入成交编号，防止重复投影')]),
 'holdings':('确认快照中的底仓；当前份额由底仓加真实成交投影',[('account_revision','INTEGER NOT NULL REFERENCES account_snapshots(revision)','所属账户快照版本'),('symbol','TEXT NOT NULL','ETF代码'),('name','TEXT NOT NULL','持仓名称'),('quantity','INTEGER NOT NULL','快照真实份额'),('cost','TEXT NOT NULL','原持仓单位成本，十进制元'),('last_price','TEXT NOT NULL','快照参考价，非实时报价')]),
 'positions':('每份计划当前未结束T仓；与成交同事务提交',[('context_key','TEXT PRIMARY KEY','计划账本命名空间'),('side','TEXT NOT NULL','long正T/short反T；非融资卖空'),('quantity','INTEGER NOT NULL','待回转份额'),('entry_price','TEXT NOT NULL','真实登记入场价'),('entry_fee','TEXT NOT NULL','入场佣金，十进制元'),('opened_date','TEXT NOT NULL','原始开仓交易日'),('payload_json','TEXT NOT NULL','完整T仓及锚点')]),
 'trade_fills':('真实登记成交；信号不能自动写入本表',[('fill_id','TEXT PRIMARY KEY','成交登记幂等编号'),('context_key','TEXT NOT NULL','所属计划账本'),('recorded_at','TEXT NOT NULL','实际登记时间'),('action','TEXT NOT NULL','buy/sell/keep_reduction'),('quantity','INTEGER NOT NULL','实际成交或确认减仓份额'),('price','TEXT','实际成交价，减仓确认记录为空'),('fee','TEXT','实际配置佣金'),('round_net','TEXT','完整T回转扣佣金净额，未完成为空'),('payload_json','TEXT NOT NULL','完整登记及账户投影依据')]),
 'market_snapshots':('页面行情快照；包含各源时间和闭合线',[('snapshot_id','TEXT PRIMARY KEY','内容哈希，去重编号'),('context_key','TEXT NOT NULL','计划账本命名空间'),('collected_at','TEXT','采样时间'),('payload_json','TEXT NOT NULL','行情快照完整JSON')]),
 'evaluations':('每轮实时判断，包括未触发和被否决的情况',[('evaluation_id','TEXT PRIMARY KEY','记录内容哈希，重试幂等'),('context_key','TEXT NOT NULL','计划账本命名空间'),('trade_date','TEXT NOT NULL','判断对应中国交易日'),('evaluated_at','TEXT NOT NULL','判断时间'),('symbol','TEXT NOT NULL','ETF代码'),('rule_version','TEXT NOT NULL','规则版本，未版本化记录标legacy'),('status','TEXT NOT NULL','判断状态/暂停原因'),('price','TEXT','当时最新价'),('score','REAL','当时联动评分，数据不足为空'),('reasons_json','TEXT NOT NULL','逐项触发及否决条件'),('payload_json','TEXT NOT NULL','配置、数据、仓位、风险与判断证据完整快照')]),
 'market_quotes':('每轮判断实际使用的行情来源与时点',[('quote_id','TEXT PRIMARY KEY','判断编号与参照角色构成的唯一编号'),('evaluation_id','TEXT NOT NULL REFERENCES evaluations(evaluation_id)','所属实时判断'),('feed_role','TEXT NOT NULL','etf或参照角色'),('instrument_key','TEXT NOT NULL','ETF代码或参照目录编号'),('provider','TEXT NOT NULL','真实数据提供源'),('quoted_at','TEXT NOT NULL','源报价时间'),('price','TEXT NOT NULL','当时报价，十进制字符串'),('delay_seconds','INTEGER NOT NULL','源声明延迟秒数'),('payload_json','TEXT NOT NULL','行情及最近闭合线，不能冒充逐笔成交')]),
 'signals':('原始候选信号与已受理通知分开记录',[('signal_id','TEXT PRIMARY KEY','内容哈希，去重编号'),('context_key','TEXT NOT NULL','所属计划账本'),('evaluation_id','TEXT','对应判断编号；老通知可能为空'),('emitted_at','TEXT NOT NULL','信号或通知时间'),('kind','TEXT NOT NULL','BUY_T/SELL_T/退出/风险类型'),('stage','TEXT NOT NULL','evaluation候选/notification已受理通知'),('quantity','INTEGER NOT NULL','建议份额，风险提示可为0'),('price','TEXT','对应最新价'),('message','TEXT NOT NULL','可读判断依据'),('payload_json','TEXT NOT NULL','完整信号及来源')]),
 'news_items':('盘前实际检索到的消息，保留原发布者与发布时间',[('news_id','TEXT PRIMARY KEY','新闻URL/发布时间/标题哈希'),('published_at','TEXT NOT NULL','新闻原发布时间'),('publisher','TEXT NOT NULL','新闻发布方'),('title','TEXT NOT NULL','新闻标题'),('url','TEXT NOT NULL','原始网页地址'),('payload_json','TEXT NOT NULL','引用编号、摘录及原始证据')]),
 'analysis_runs':('每次盘前模型分析，成功失败与演练均保留',[('run_id','TEXT PRIMARY KEY','分析运行编号'),('plan_date','TEXT NOT NULL','目标计划日期'),('status','TEXT NOT NULL','running/failed/complete/preview'),('started_at','TEXT','分析开始时间'),('finished_at','TEXT','分析完成时间'),('model','TEXT','实际使用的模型'),('fallback_used','INTEGER NOT NULL','是否使用备用模型'),('payload_json','TEXT NOT NULL','分析结果、数据缺口及实际模型用量；不含API密钥')]),
 'daily_reviews':('每日收盘复盘；实际成交与模拟信号独立统计',[('trade_date','TEXT PRIMARY KEY','复盘交易日'),('generated_at','TEXT NOT NULL','复盘生成时间'),('status','TEXT NOT NULL','complete/no_data等状态'),('actual_rounds','INTEGER NOT NULL','真实登记完整回转数'),('actual_win_rate','REAL','真实成交完整回转胜率，没样本为空'),('actual_net','TEXT NOT NULL','真实T净额，十进制元'),('simulated_rounds','INTEGER NOT NULL','假设模拟完整回转数'),('simulated_win_rate','REAL','模拟胜率，不得冒充真实胜率'),('payload_json','TEXT NOT NULL','分时、判断分析、费用、局限与完整报告')]),
 'event_journal':('兼容原事件审计日志，数据库为权威存储',[('event_id','TEXT PRIMARY KEY','内容哈希，去重编号'),('context_key','TEXT NOT NULL','计划账本命名空间'),('recorded_at','TEXT','事件记录时间'),('payload_json','TEXT NOT NULL','原始事件完整JSON')]),
}
INDEXES = [
 'CREATE UNIQUE INDEX IF NOT EXISTS uq_schema_comments ON schema_comments(table_name,column_name)',
 'CREATE UNIQUE INDEX IF NOT EXISTS uq_holdings_snapshot ON holdings(account_revision,symbol)',
 'CREATE INDEX IF NOT EXISTS ix_evaluation_day ON evaluations(context_key,trade_date,evaluated_at)',
 'CREATE INDEX IF NOT EXISTS ix_quotes_evaluation ON market_quotes(evaluation_id)',
 'CREATE INDEX IF NOT EXISTS ix_fills_context ON trade_fills(context_key,recorded_at)',
 'CREATE INDEX IF NOT EXISTS ix_signals_context ON signals(context_key,emitted_at)',
 'CREATE INDEX IF NOT EXISTS ix_news_date ON news_items(published_at)',
 'CREATE INDEX IF NOT EXISTS ix_event_context_time ON event_journal(context_key,recorded_at)',
]

def schema_sql():
    blocks=['-- SQLite schema v1. 金额使用十进制文本。字段说明同时保存在schema_comments。']
    for table,(comment,columns) in TABLES.items():
        lines=[f'-- {comment}',f'CREATE TABLE IF NOT EXISTS {table} (']
        for i,(name,definition,note) in enumerate(columns):
            lines.append(f'  {name} {definition}'+(',' if i<len(columns)-1 else '')+f' -- {note}')
        lines.append(');');blocks.append('\n'.join(lines))
    return '\n\n'.join(blocks)+'\n\n'+';\n'.join(INDEXES)+';\n'
