import glob
import json
import os
import re
import shlex
import sqlite3
import sys
import time
try:
    from .civ6_client import Civ6Tuner
except ImportError:
    from civ6_client import Civ6Tuner

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_RUN_DIR = os.environ.get("CIV6_RUN_DIR", os.path.join(_REPO_ROOT, "run_state"))
DEFAULT_SNAPSHOT_PATH = os.path.join(DEFAULT_RUN_DIR, "latest_turn_snapshot.json")
DEFAULT_HEARTBEAT_PATH = os.path.join(DEFAULT_RUN_DIR, "heartbeat.json")
SNAPSHOT_JSON_PATH = os.environ.get("CIV6_SNAPSHOT_PATH", DEFAULT_SNAPSHOT_PATH)
HEARTBEAT_JSON_PATH = os.environ.get("CIV6_HEARTBEAT_PATH", DEFAULT_HEARTBEAT_PATH)
_HEARTBEAT_ENABLED = True
_NO_CLOSE_UI_GLOBAL = False

VALID_SKIP_REASONS = {
    "HEALING",
    "GARRISON_DEFENSE",
    "HOLD_TILE",
    "ESCORT",
    "AIR_STANDBY",
    "EUREKA_HOLD",
    "FORTIFY_HOLD",
}


def _run_dir_for(snap_path=None):
    p = snap_path or os.environ.get("CIV6_SNAPSHOT_PATH", SNAPSHOT_JSON_PATH)
    return os.path.dirname(os.path.abspath(p))

SUMMARY_LUA = r'''
local pID = Game.GetLocalPlayer()
local p = Players[pID]
local cfg = PlayerConfigurations[pID]
local tech = p:GetTechs()
local cul = p:GetCulture()
local t = p:GetTreasury()
local rel = p:GetReligion()
local curTechIdx = tech:GetResearchingTech()
local curTechName = curTechIdx >= 0 and GameInfo.Technologies[curTechIdx].TechnologyType or "NONE"
local curCivIdx = cul:GetProgressingCivic()
local curCivName = curCivIdx >= 0 and GameInfo.Civics[curCivIdx].CivicType or "NONE"
local myMil = 0
pcall(function() myMil = p:GetStats():GetMilitaryStrength() end)
print(string.format("TURN=%d|ACT=%s|ALIVE=%s|CIV=%s|Gold=%.0f(+%.0f)|Sci=%.1f|Cul=%.1f|Faith=%.0f(+%.0f)|Mil=%d|Tech=%s|Civic=%s",
    Game.GetCurrentGameTurn(), tostring(p:IsTurnActive()), tostring(p:IsAlive()),
    tostring(cfg:GetCivilizationTypeName()),
    t:GetGoldBalance(), t:GetGoldYield() - t:GetTotalMaintenance(),
    tech:GetScienceYield(), cul:GetCultureYield(),
    rel:GetFaithBalance(), rel:GetFaithYield(), myMil,
    curTechName, curCivName))

local unlocked = {}
for row in GameInfo.Technologies() do
    if tech:HasTech(row.Index) then
        table.insert(unlocked, (row.TechnologyType:gsub("TECH_", "")))
    end
end
print("TECHS_DONE|" .. tostring(#unlocked) .. "|" .. table.concat(unlocked, ","))

local cityCoords = {}
for _, c in p:GetCities():Members() do
    local bq = c:GetBuildQueue()
    local cur = bq:CurrentlyBuilding()
    local g = c:GetGrowth()
    local growT = (g and g.GetTurnsUntilGrowth) and g:GetTurnsUntilGrowth() or -1
    local housing = (g and g.GetHousing) and g:GetHousing() or -1
    local hp = 200
    pcall(function()
        local cc = c:GetDistricts():GetDistrictByIndex(0)
        hp = cc:GetMaxDamage(DefenseTypes.DISTRICT_GARRISON) - cc:GetDamage(DefenseTypes.DISTRICT_GARRISON)
    end)
    table.insert(cityCoords, {c:GetX(), c:GetY(), Locale.Lookup(c:GetName())})
    print(string.format("CITY|id=%d|%s|(%d,%d)|pop=%d|h=%.1f|growT=%d|hp=%d|prod=%s",
        c:GetID(), Locale.Lookup(c:GetName()), c:GetX(), c:GetY(),
        c:GetPopulation(), housing, growT, hp, tostring(cur)))
end

for _, u in p:GetUnits():Members() do
    if u:GetX() >= 0 and u:GetY() >= 0 then
        local ui = GameInfo.Units[u:GetType()]
        local canPromo, canUp = false, false
        pcall(function()
            local exp = u:GetExperience()
            if ui and ui.PromotionClass and ui.PromotionClass ~= "" and exp and exp:GetExperienceForNextLevel() > 0 and exp:GetExperiencePoints() >= exp:GetExperienceForNextLevel() then
                for pr in GameInfo.UnitPromotions() do
                    if pr.PromotionClass == ui.PromotionClass then
                        if UnitManager.CanStartCommand(u, UnitCommandTypes.PROMOTE, { [UnitCommandTypes.PARAM_PROMOTION_TYPE] = pr.Index }) then
                            canPromo = true
                            break
                        end
                    end
                end
            end
        end)
        pcall(function() canUp = UnitManager.CanStartCommand(u, UnitCommandTypes.UPGRADE) end)
        print(string.format("UNIT|id=%d|%s|(%d,%d)|mv=%.1f/%.1f|hp=%d/%d|chg=%d|promo=%s|up=%s",
            u:GetID(), ui.UnitType, u:GetX(), u:GetY(),
            u:GetMovesRemaining(), u:GetMaxMoves(),
            u:GetMaxDamage() - u:GetDamage(), u:GetMaxDamage(),
            u:GetBuildCharges(), tostring(canPromo), tostring(canUp)))
    end
end

local dip = p:GetDiplomacy()
if dip then
    for i = 0, 62 do
        if i ~= pID and Players[i] and Players[i]:IsAlive() and dip:HasMet(i) then
            local oCfg = PlayerConfigurations[i]
            if Players[i]:IsMajor() then
                local oMil = 0
                pcall(function() oMil = Players[i]:GetStats():GetMilitaryStrength() end)
                local atWar = dip:IsAtWarWith(i)
                local hasDel, isFriend = false, false
                pcall(function() hasDel = dip:HasDelegationAt(i) end)
                pcall(function() isFriend = dip:HasDeclaredFriendship(i) end)
                print(string.format("MAJOR|P%d|%s|war=%s|friend=%s|mil=%d|del=%s",
                    i, tostring(oCfg:GetCivilizationTypeName()):gsub("CIVILIZATION_", ""),
                    tostring(atWar), tostring(isFriend), oMil, tostring(hasDel)))
            elseif i ~= 62 then
                print(string.format("CS|P%d|%s", i, tostring(oCfg:GetCivilizationTypeName()):gsub("CIVILIZATION_", "")))
            end
        end
    end
end
'''

SNAPSHOT_LUA = r'''
local function safe(s)
    local out = tostring(s or "")
    out = out:gsub("|", "/"):gsub("[\r\n]+", " ")
    return out
end

local pID = Game.GetLocalPlayer()
local p = Players[pID]
local cfg = PlayerConfigurations[pID]
local tech = p:GetTechs()
local cul = p:GetCulture()
local treas = p:GetTreasury()
local rel = p:GetReligion()
local dip = p:GetDiplomacy()
local vis = PlayersVisibility[pID]

local turn = Game.GetCurrentGameTurn()
local act = p:IsTurnActive()
local alive = p:IsAlive()
local civName = tostring(cfg:GetCivilizationTypeName())
local score, mil = 0, 0
pcall(function() score = p:GetScore() end)
pcall(function() mil = p:GetStats():GetMilitaryStrength() end)

local gold, gpt = 0, 0
pcall(function()
    gold = treas:GetGoldBalance()
    gpt = treas:GetGoldYield() - treas:GetTotalMaintenance()
end)

local sci, culY, faith, faithPT = 0, 0, 0, 0
pcall(function() sci = tech:GetScienceYield() end)
pcall(function() culY = cul:GetCultureYield() end)
pcall(function()
    faith = rel:GetFaithBalance()
    faithPT = rel:GetFaithYield()
end)

local favor, favorPT = 0, 0
pcall(function() favor = p:GetFavor() end)
pcall(function() favorPT = p:GetFavorPerTurn() end)

local tradeAct, tradeCap = 0, 0
pcall(function()
    local tr = p:GetTrade()
    if tr then
        tradeAct = tr:GetNumOutgoingRoutes()
        tradeCap = tr:GetOutgoingRouteCapacity()
    end
end)

local curTechName, curTechT = "NONE", -1
pcall(function()
    local idx = tech:GetResearchingTech()
    if idx and idx >= 0 and GameInfo.Technologies[idx] then
        curTechName = GameInfo.Technologies[idx].TechnologyType
        if tech.GetTurnsLeft then curTechT = tech:GetTurnsLeft() end
    end
end)

local curCivName, curCivT, govName = "NONE", -1, "NONE"
pcall(function()
    local idx = cul:GetProgressingCivic()
    if idx and idx >= 0 and GameInfo.Civics[idx] then
        curCivName = GameInfo.Civics[idx].CivicType
        if cul.GetTurnsLeft then curCivT = cul:GetTurnsLeft() end
    end
    local gIdx = cul:GetCurrentGovernment()
    if gIdx and gIdx >= 0 and GameInfo.Governments[gIdx] then
        govName = GameInfo.Governments[gIdx].GovernmentType
    end
end)

local pantheonName = "NONE"
pcall(function()
    local pIdx = rel and rel:GetPantheon() or -1
    if pIdx and pIdx >= 0 and GameInfo.Beliefs[pIdx] then
        pantheonName = GameInfo.Beliefs[pIdx].BeliefType
    end
end)

print(string.format("SNAP_META|%d|%s|%s|%s|%d|%d|%.1f|%.1f|%.1f|%.1f|%.1f|%.1f|%d|%d|%d|%d|%s|%d|%s|%d|%s|%s",
    turn, tostring(act), tostring(alive), safe(civName), score, mil,
    gold, gpt, sci, culY, faith, faithPT, favor, favorPT,
    tradeAct, tradeCap, safe(curTechName), curTechT, safe(curCivName), curCivT, safe(govName), safe(pantheonName)))

-- Game Speed (v5: auto-detect Marathon 300 / Epic 150 / Standard 100)
pcall(function()
    local spdHash = GameConfiguration and GameConfiguration.GetGameSpeedType and GameConfiguration.GetGameSpeedType() or nil
    local spdName, spdMult = "GAMESPEED_STANDARD", 100
    if spdHash then
        local sRow = GameInfo.GameSpeeds[spdHash]
        if sRow then
            spdName = sRow.GameSpeedType or spdName
            spdMult = sRow.CostMultiplier or spdMult
        else
            for r in GameInfo.GameSpeeds() do
                if r.Hash == spdHash or r.Index == spdHash then
                    spdName = r.GameSpeedType
                    spdMult = r.CostMultiplier or spdMult
                    break
                end
            end
        end
    end
    print(string.format("SNAP_SPEED|%s|%d", safe(spdName), spdMult))
end)

-- Era
pcall(function()
    local eras = Game.GetEras()
    if eras then
        local curEra = eras:GetCurrentEra()
        local eraScore = eras:GetPlayerCurrentScore(pID)
        local dark = eras:GetPlayerDarkAgeThreshold(pID)
        local golden = eras:GetPlayerGoldenAgeThreshold(pID)
        local rawCd = eras:GetNextEraCountdown()
        local cd = (rawCd and rawCd >= 0) and (rawCd + 1) or -1
        print(string.format("SNAP_ERA|%d|%d|%d|%d|%d", curEra, eraScore, dark, golden, cd))
    end
end)

-- Techs
pcall(function()
    local unlocked = {}
    for row in GameInfo.Technologies() do
        if tech:HasTech(row.Index) then
            table.insert(unlocked, row.TechnologyType)
        end
    end
    print("SNAP_TECHS|" .. tostring(#unlocked) .. "|" .. table.concat(unlocked, ","))
end)

-- Civics, Slotted Policies & Policy Slot Types
pcall(function()
    local unlocked = {}
    for row in GameInfo.Civics() do
        if cul:HasCivic(row.Index) then
            table.insert(unlocked, row.CivicType)
        end
    end
    local pols = {}
    local nSlots = 0
    pcall(function() nSlots = cul:GetNumPolicySlots() end)
    for slot = 0, nSlots - 1 do
        local pIdx = cul:GetSlotPolicy(slot)
        local pName = "EMPTY"
        if pIdx and pIdx >= 0 and GameInfo.Policies[pIdx] then
            pName = GameInfo.Policies[pIdx].PolicyType
            table.insert(pols, pName)
        end
        local sType = "UNKNOWN"
        pcall(function()
            local stIdx = cul:GetSlotType(slot)
            if stIdx and GameInfo.GovernmentSlots[stIdx] then
                sType = GameInfo.GovernmentSlots[stIdx].GovernmentSlotType
            end
        end)
        print(string.format("SNAP_POLICY_SLOT|%d|%s|%s", slot, safe(sType), safe(pName)))
    end
    local unlockCost = -1
    pcall(function() unlockCost = cul:GetCostToUnlockPolicies() or -1 end)
    print("SNAP_POLICY_UNLOCK|" .. tostring(unlockCost))
    print("SNAP_CIVICS|" .. tostring(#unlocked) .. "|" .. table.concat(pols, ",") .. "|" .. table.concat(unlocked, ","))
end)

-- Strategic & Luxury Resources
pcall(function()
    local pr = p:GetResources()
    if pr then
        for row in GameInfo.Resources() do
            if row.ResourceClassType == "RESOURCECLASS_STRATEGIC" then
                local revealed = true
                if row.PrereqTech and GameInfo.Technologies[row.PrereqTech] then
                    revealed = tech:HasTech(GameInfo.Technologies[row.PrereqTech].Index)
                end
                local amt, acc, cap, uDem, pDem = 0, 0, 0, 0, 0
                pcall(function() amt = pr:GetResourceAmount(row.Index) end)
                pcall(function() acc = pr:GetResourceAccumulationPerTurn(row.Index) end)
                pcall(function() cap = pr:GetResourceStockpileCap(row.Index) end)
                pcall(function() uDem = pr:GetUnitResourceDemandPerTurn(row.Index) end)
                pcall(function() pDem = pr:GetPowerResourceDemandPerTurn(row.Index) end)
                if revealed or amt > 0 or acc > 0 then
                    print(string.format("SNAP_STRAT|%s|%d|%d|%d|%d|%d", row.ResourceType, amt, acc, cap, uDem, pDem))
                end
            elseif row.ResourceClassType == "RESOURCECLASS_LUXURY" then
                local amt = 0
                pcall(function() amt = pr:GetResourceAmount(row.Index) end)
                if amt and amt > 0 then
                    print(string.format("SNAP_LUX|%s|%d", row.ResourceType, amt))
                end
            end
        end
    end
end)

-- Governors & Titles
pcall(function()
    local pg = p:GetGovernors()
    if pg then
        local totalPts = pg:GetGovernorPoints() or 0
        local spentPts = pg:GetGovernorPointsSpent() or 0
        print(string.format("SNAP_GOV_PTS|%d|%d|%d", totalPts - spentPts, totalPts, spentPts))
        local bHas, tGovs = pg:GetGovernorList()
        if bHas and tGovs then
            for _, g in ipairs(tGovs) do
                local gTypeIdx = g:GetType()
                local gRow = GameInfo.Governors[gTypeIdx]
                local gName = gRow and gRow.GovernorType or tostring(gTypeIdx)
                local cObj = g:GetAssignedCity()
                local cid = cObj and cObj:GetID() or -1
                local cOwner = cObj and cObj:GetOwner() or -1
                local cName = cObj and safe(Locale.Lookup(cObj:GetName())) or "NONE"
                local est = false
                local neutT, estLeft = 0, 0
                pcall(function()
                    if g.GetNeutralizedTurns then neutT = g:GetNeutralizedTurns() or 0 end
                    if g.IsEstablished then est = g:IsEstablished()
                    else est = (neutT == 0) end
                    if cObj and not est and g.GetTurnsToEstablish and g.GetTurnsOnSite then
                        estLeft = math.max(0, (g:GetTurnsToEstablish() or 0) - (g:GetTurnsOnSite() or 0))
                    end
                end)
                local promos = {}
                for prRow in GameInfo.GovernorPromotions() do
                    local hasP = false
                    pcall(function() hasP = g:HasPromotion(prRow.Hash) end)
                    if hasP then table.insert(promos, prRow.GovernorPromotionType) end
                end
                print(string.format("SNAP_GOV|%s|%d|%d|%s|%s|%d|%d|%s",
                    safe(gName), cOwner, cid, cName, tostring(est), estLeft, neutT, table.concat(promos, ",")))
            end
        end
    end
end)

-- Own Cities + Pillaged Districts/Buildings
local cityCoords = {}
for _, c in p:GetCities():Members() do
    local cx, cy = c:GetX(), c:GetY()
    local cname = safe(Locale.Lookup(c:GetName()))
    table.insert(cityCoords, {cx, cy, cname})

    local bq = c:GetBuildQueue()
    local prodName, prodT = "NONE", -1
    pcall(function()
        if bq.CurrentlyBuilding then
            local cb = bq:CurrentlyBuilding()
            if cb and tostring(cb) ~= "" and tostring(cb) ~= "NONE" and tostring(cb) ~= "nil" then
                prodName = tostring(cb)
            end
        end
    end)
    if prodName == "NONE" then
        pcall(function()
            local h = bq:GetCurrentProductionTypeHash()
            if h and h ~= 0 then
                local row = GameInfo.Units[h] or GameInfo.Buildings[h] or GameInfo.Districts[h] or GameInfo.Projects[h]
                if row then prodName = row.UnitType or row.BuildingType or row.DistrictType or row.ProjectType or ("HASH_" .. tostring(h))
                else prodName = "HASH_" .. tostring(h) end
            end
        end)
    end
    pcall(function() prodT = bq:GetTurnsLeft() end)

    local housing, growT = -1, -1
    pcall(function()
        local g = c:GetGrowth()
        if g then
            housing = g:GetHousing()
            growT = g:GetTurnsUntilGrowth()
        end
    end)

    local hp, maxHp, walls, maxWalls, defCS = 200, 200, 0, 0, 0
    local dists, pillDists, pillBldgs = {}, {}, {}
    pcall(function()
        local cc = nil
        for _, d in c:GetDistricts():Members() do
            local dRow = GameInfo.Districts[d:GetType()]
            if dRow then
                table.insert(dists, dRow.DistrictType)
                if dRow.DistrictType == "DISTRICT_CITY_CENTER" then cc = d end
                local isP = false
                pcall(function() isP = d:IsPillaged() end)
                if isP then table.insert(pillDists, dRow.DistrictType) end
            end
        end
        if not cc then cc = c:GetDistricts():GetDistrictByIndex(0) end
        if cc then
            maxHp = cc:GetMaxDamage(DefenseTypes.DISTRICT_GARRISON)
            hp = maxHp - cc:GetDamage(DefenseTypes.DISTRICT_GARRISON)
            maxWalls = cc:GetMaxDamage(DefenseTypes.DISTRICT_OUTER)
            walls = maxWalls - cc:GetDamage(DefenseTypes.DISTRICT_OUTER)
            defCS = math.floor((cc:GetDefenseStrength() or 0) + 0.5)
        end
    end)
    pcall(function()
        local cb = c:GetBuildings()
        if cb and cb.IsPillaged then
            for bRow in GameInfo.Buildings() do
                local isP = false
                pcall(function() isP = cb:HasBuilding(bRow.Index) and cb:IsPillaged(bRow.Index) end)
                if isP then table.insert(pillBldgs, bRow.BuildingType) end
            end
        end
    end)

    local loy, loyPT, convT = 100.0, 0.0, 0
    pcall(function()
        local ci = c:GetCulturalIdentity()
        if ci then
            loy = ci:GetLoyalty() or 100.0
            loyPT = ci:GetLoyaltyPerTurn() or 0.0
            convT = ci:GetTurnsToConversion() or 0
        end
    end)

    local yF, yP, yG, yS, yC = 0, 0, 0, 0, 0
    pcall(function()
        yF = c:GetYield(YieldTypes.FOOD) or 0
        yP = c:GetYield(YieldTypes.PRODUCTION) or 0
        yG = c:GetYield(YieldTypes.GOLD) or 0
        yS = c:GetYield(YieldTypes.SCIENCE) or 0
        yC = c:GetYield(YieldTypes.CULTURE) or 0
    end)

    local canRepairWalls = false
    pcall(function()
        if maxWalls > 0 and walls < maxWalls then
            local repRow = GameInfo.Projects["PROJECT_REPAIR_OUTER_DEFENSES"]
            if repRow then
                local rtp = {
                    [CityOperationTypes.PARAM_PROJECT_TYPE] = repRow.Hash,
                    [CityOperationTypes.PARAM_INSERT_MODE] = CityOperationTypes.VALUE_EXCLUSIVE,
                }
                canRepairWalls = CityManager.CanStartOperation(c, CityOperationTypes.BUILD, rtp) and true or false
            end
        end
    end)
    print(string.format("SNAP_CITY|%d|%s|%d|%d|%d|%.1f|%d|%d|%d|%d|%d|%d|%.1f|%.1f|%d|%.1f|%.1f|%.1f|%.1f|%.1f|%s|%d|%s",
        c:GetID(), cname, cx, cy, c:GetPopulation(), housing, growT,
        hp, maxHp, walls, maxWalls, defCS, loy, loyPT, convT,
        yF, yP, yG, yS, yC, safe(prodName), prodT, table.concat(dists, ",")))
    if maxWalls > 0 and walls < maxWalls then
        print(string.format("SNAP_CITY_WALL_REPAIR|%d|%s", c:GetID(), tostring(canRepairWalls)))
    end
    if #pillDists > 0 or #pillBldgs > 0 then
        print(string.format("SNAP_CITY_PILLAGED|%d|%s|%s", c:GetID(), table.concat(pillDists, ","), table.concat(pillBldgs, ",")))
    end
end

-- Pending Captured City Popups
pcall(function()
    local nc = p:GetCities():GetNextCapturedCity()
    if nc then
        print(string.format("SNAP_CAPTURED_PENDING|%d|%s|%d|%d", nc:GetID(), safe(Locale.Lookup(nc:GetName())), nc:GetX(), nc:GetY()))
    end
end)

-- Active Outgoing Trade Routes (lives on city:GetTrade():GetOutgoingRoutes!)
local activeTraderIDs = {}
pcall(function()
    local seen = {}
    for _, c in p:GetCities():Members() do
        local tr = c:GetTrade()
        if tr and tr.GetOutgoingRoutes then
            for _, r in ipairs(tr:GetOutgoingRoutes() or {}) do
                local uid = r.TraderUnitID or -1
                if uid >= 0 then activeTraderIDs[uid] = true end
                if not seen[uid] then
                    seen[uid] = true
                    local origId = r.OriginCityID or c:GetID()
                    local destPid = r.DestinationCityPlayer or -1
                    local destCid = r.DestinationCityID or -1
                    local destCiv = "UNKNOWN"
                    if destPid >= 0 and PlayerConfigurations[destPid] then
                        destCiv = tostring(PlayerConfigurations[destPid]:GetCivilizationTypeName()):gsub("CIVILIZATION_", "")
                    end
                    print(string.format("SNAP_ROUTE|%d|%d|%d|%s", origId, destPid, destCid, safe(destCiv)))
                end
            end
        end
    end
end)

-- Spy Capacity
local spyCap = 0
local activeSpies = 0
pcall(function() if dip and dip.GetSpyCapacity then spyCap = dip:GetSpyCapacity() or 0 end end)

-- Own Units + Upgrade Cost/Target + Formation + Spy/Trader State
local unitCoords = {}
local unitCounts = {}
for _, u in p:GetUnits():Members() do
    local ux, uy = u:GetX(), u:GetY()
    if ux >= 0 and uy >= 0 then
        table.insert(unitCoords, {ux, uy})
        local ui = GameInfo.Units[u:GetType()]
        local uType = ui and ui.UnitType or "UNKNOWN"
        unitCounts[uType] = (unitCounts[uType] or 0) + 1
        local canPromo, canUp = false, false
        local availPromos, ownedPromos = {}, {}
        local xpCur, xpNext, uLvl = 0, 0, 1
        local upCost, upTarget = 0, ""
        pcall(function()
            local exp = u:GetExperience()
            if exp then
                xpCur = exp:GetExperiencePoints() or 0
                xpNext = exp:GetExperienceForNextLevel() or 0
                uLvl = exp:GetLevel() or 1
                if exp.GetPromotions then
                    for _, pid in ipairs(exp:GetPromotions() or {}) do
                        local pr = GameInfo.UnitPromotions[pid]
                        if pr then table.insert(ownedPromos, pr.UnitPromotionType) end
                    end
                end
            end
            if ui and ui.PromotionClass and ui.PromotionClass ~= "" and exp and xpNext > 0 and xpCur >= xpNext then
                for pr in GameInfo.UnitPromotions() do
                    if pr.PromotionClass == ui.PromotionClass then
                        if UnitManager.CanStartCommand(u, UnitCommandTypes.PROMOTE, { [UnitCommandTypes.PARAM_PROMOTION_TYPE] = pr.Index }) then
                            canPromo = true
                            table.insert(availPromos, pr.UnitPromotionType)
                        end
                    end
                end
            end
        end)
        pcall(function()
            local bCan, tRes = UnitManager.CanStartCommand(u, UnitCommandTypes.UPGRADE, true)
            canUp = bCan and true or false
            if tRes and UnitCommandResults and tRes[UnitCommandResults.UNIT_TYPE] then
                local ur = GameInfo.Units[tRes[UnitCommandResults.UNIT_TYPE]]
                if ur then upTarget = ur.UnitType end
            end
        end)
        pcall(function() upCost = u:GetUpgradeCost() or 0 end)
        local fmt = "STANDARD"
        pcall(function()
            if u.GetMilitaryFormation then
                local mf = u:GetMilitaryFormation()
                if mf == 2 or (MilitaryFormationTypes and (mf == MilitaryFormationTypes.ARMY_FORMATION or mf == MilitaryFormationTypes.ARMY_MILITARY_FORMATION)) then
                    fmt = "ARMY"
                elseif mf == 1 or (MilitaryFormationTypes and (mf == MilitaryFormationTypes.CORPS_FORMATION or mf == MilitaryFormationTypes.CORPS_MILITARY_FORMATION)) then
                    fmt = "CORPS"
                end
            end
        end)
        local spyOp, spyLeft = "NONE", 0
        if uType == "UNIT_SPY" then
            activeSpies = activeSpies + 1
            pcall(function()
                local op = u.GetSpyOperation and u:GetSpyOperation() or -1
                if op and op >= 0 then
                    local opRow = GameInfo.UnitOperations[op]
                    spyOp = opRow and opRow.OperationType or ("OP_" .. tostring(op))
                    local endT = u.GetSpyOperationEndTurn and u:GetSpyOperationEndTurn() or turn
                    spyLeft = math.max(0, endT - turn)
                end
            end)
        end
        local traderIdle = false
        if ui and ui.MakeTradeRoute then
            traderIdle = not (activeTraderIDs[u:GetID()] == true)
        end
        local fortTurns = 0
        pcall(function() if u.GetFortifyTurns then fortTurns = u:GetFortifyTurns() or 0 end end)
        print(string.format("SNAP_UNIT|%d|%s|%d|%d|%.1f|%.1f|%d|%d|%d|%s|%s|%s|%s|%d|%s|%d",
            u:GetID(), uType, ux, uy,
            u:GetMovesRemaining(), u:GetMaxMoves(),
            u:GetMaxDamage() - u:GetDamage(), u:GetMaxDamage(),
            u:GetBuildCharges(), tostring(canPromo), tostring(canUp),
            fmt, safe(spyOp), spyLeft, tostring(traderIdle), fortTurns))
        if upCost > 0 or upTarget ~= "" then
            print(string.format("SNAP_UNIT_UPGRADE|%d|%d|%s", u:GetID(), upCost, safe(upTarget)))
        end
        if uLvl > 1 or xpCur > 0 or #ownedPromos > 0 or #availPromos > 0 then
            print(string.format("SNAP_UNIT_XP|%d|%d|%d|%d|%s|%s",
                u:GetID(), uLvl, xpCur, xpNext, table.concat(ownedPromos, ","), table.concat(availPromos, ",")))
        end
    end
end
print(string.format("SNAP_SPY_CAP|%d|%d", activeSpies, spyCap))

-- Banked Envoys
local tokensToGive = 0
pcall(function() tokensToGive = p:GetInfluence():GetTokensToGive() or 0 end)
print("SNAP_ENVOY_BANK|" .. tostring(tokensToGive))

-- Met Majors, Diplomacy Extra, Active Deals & Met City-States
if dip then
    for i = 0, 62 do
        if i ~= pID and Players[i] and Players[i]:IsAlive() and dip:HasMet(i) then
            local oCfg = PlayerConfigurations[i]
            local oCiv = tostring(oCfg:GetCivilizationTypeName()):gsub("CIVILIZATION_", "")
            if Players[i]:IsMajor() then
                local oMil, oScore, oCities, oGold, oGPT = 0, 0, 0, 0, 0
                local atWar, isFriend, hasDel = false, false, false
                pcall(function() oMil = Players[i]:GetStats():GetMilitaryStrength() end)
                pcall(function() oScore = Players[i]:GetScore() end)
                pcall(function() oCities = Players[i]:GetCities():GetCount() end)
                pcall(function()
                    local ot = Players[i]:GetTreasury()
                    oGold = ot:GetGoldBalance()
                    oGPT = ot:GetGoldYield() - ot:GetTotalMaintenance()
                end)
                pcall(function() atWar = dip:IsAtWarWith(i) end)
                pcall(function() isFriend = dip:HasDeclaredFriendship(i) end)
                pcall(function() hasDel = dip:HasDelegationAt(i) end)
                print(string.format("SNAP_MAJOR|%d|%s|%s|%s|%s|%d|%d|%d|%.1f|%.1f",
                    i, safe(oCiv), tostring(atWar), tostring(isFriend), tostring(hasDel),
                    oMil, oScore, oCities, oGold, oGPT))

                local denUs, weDen, allyType, peaceRem = false, false, "NONE", 0
                pcall(function()
                    local oDip = Players[i]:GetDiplomacy()
                    if oDip and oDip.HasDenounced then denUs = oDip:HasDenounced(pID) or false end
                    if dip.HasDenounced then weDen = dip:HasDenounced(i) or false end
                    local denRow = GameInfo.DiplomaticStates["DIPLO_STATE_DENOUNCED"]
                    if denRow and not weDen and not denUs then
                        local oAI = Players[i]:GetDiplomaticAI()
                        if oAI and oAI:GetDiplomaticStateIndex(pID) == denRow.Index then
                            weDen = true
                        end
                    end
                end)
                pcall(function()
                    if dip.GetAllianceType then
                        local at = dip:GetAllianceType(i)
                        if at and at ~= -1 and GameInfo.Alliances and GameInfo.Alliances[at] then
                            allyType = GameInfo.Alliances[at].AllianceType
                        elseif at and at ~= -1 then
                            allyType = tostring(at)
                        end
                    end
                end)
                pcall(function()
                    if dip.GetPeaceTreatyTurnsRemaining then
                        peaceRem = dip:GetPeaceTreatyTurnsRemaining(i) or 0
                    end
                end)
                print(string.format("SNAP_MAJOR_EXTRA|%d|%s|%s|%s|%d",
                    i, tostring(denUs), tostring(weDen), safe(allyType), peaceRem))

                -- Active Deals with player i
                pcall(function()
                    local deals = DealManager.GetPlayerDeals(pID, i)
                    for _, d in ipairs(deals or {}) do
                        local parts = {}
                        for it in d:Items() do
                            local fromId = it:GetFromPlayerID()
                            local itType = it:GetType()
                            local tName = tostring(itType)
                            if itType == DealItemTypes.GOLD then tName = "GOLD"
                            elseif itType == DealItemTypes.RESOURCES then
                                local vt = it.GetValueTypeName and it:GetValueTypeName() or tostring(it:GetSubType())
                                tName = "RES:" .. tostring(vt):gsub("RESOURCE_", "")
                            elseif itType == DealItemTypes.FAVOR then tName = "FAVOR"
                            elseif itType == DealItemTypes.AGREEMENTS then tName = "AGR:" .. tostring(it:GetSubType()) end
                            table.insert(parts, string.format("P%d:%s(%d,%dt)", fromId, tName, it:GetAmount(), it:GetDuration()))
                        end
                        if #parts > 0 then
                            print(string.format("SNAP_ACTIVE_DEAL|%d|%s|%s", i, safe(oCiv), safe(table.concat(parts, ";"))))
                        end
                    end
                end)

                -- Revealed neighbor cities
                if vis then
                    pcall(function()
                        for _, ec in Players[i]:GetCities():Members() do
                            local ecx, ecy = ec:GetX(), ec:GetY()
                            if vis:IsRevealed(ecx, ecy) then
                                local visNow = vis:IsVisible(ecx, ecy)
                                local eName = safe(Locale.Lookup(ec:GetName()))
                                local ePop = ec:GetPopulation()
                                local eHp, eMaxHp, eW, eMaxW, eDef = 200, 200, 0, 0, 0
                                pcall(function()
                                    local ecc = Players[i]:GetDistricts():FindID(ec:GetDistrictID())
                                    if ecc then
                                        eMaxHp = ecc:GetMaxDamage(DefenseTypes.DISTRICT_GARRISON)
                                        eHp = eMaxHp - ecc:GetDamage(DefenseTypes.DISTRICT_GARRISON)
                                        eMaxW = ecc:GetMaxDamage(DefenseTypes.DISTRICT_OUTER)
                                        eW = eMaxW - ecc:GetDamage(DefenseTypes.DISTRICT_OUTER)
                                        eDef = math.floor((ecc:GetDefenseStrength() or 0) + 0.5)
                                    end
                                end)
                                local minD = 99
                                for _, cc in ipairs(cityCoords) do
                                    local d = Map.GetPlotDistance(ecx, ecy, cc[1], cc[2])
                                    if d < minD then minD = d end
                                end
                                print(string.format("SNAP_VIS_CITY|%d|%s|%s|%d|%d|%d|%d|%d|%d|%d|%d|%s|%d",
                                    i, safe(oCiv), eName, ecx, ecy, ePop, eDef, eHp, eMaxHp, eW, eMaxW, tostring(visNow), minD))
                            end
                        end
                    end)
                end
            elseif i ~= 62 then
                local ourEnv, suzID, maxOther = 0, -1, 0
                pcall(function()
                    local inf = Players[i]:GetInfluence()
                    if inf then
                        ourEnv = inf:GetTokensReceived(pID) or 0
                        suzID = inf:GetSuzerain() or -1
                        for op = 0, 62 do
                            if op ~= pID and Players[op] and Players[op]:IsMajor() and Players[op]:IsAlive() then
                                local t = inf:GetTokensReceived(op) or 0
                                if t > maxOther then maxOther = t end
                            end
                        end
                    end
                end)
                print(string.format("SNAP_CS|%d|%s|%d|%d|%d", i, safe(oCiv), ourEnv, suzID, maxOther))
            end
        end
    end
end

-- Great People Timeline
pcall(function()
    local gp = Game.GetGreatPeople()
    if gp then
        local wanted = {
            GREAT_PERSON_CLASS_ENGINEER = true,
            GREAT_PERSON_CLASS_SCIENTIST = true,
            GREAT_PERSON_CLASS_MERCHANT = true,
            GREAT_PERSON_CLASS_GENERAL = true,
        }
        local tl = gp:GetTimeline()
        if tl then
            for _, entry in ipairs(tl) do
                local clsRow = entry.Class and GameInfo.GreatPersonClasses[entry.Class] or nil
                if clsRow and wanted[clsRow.GreatPersonClassType] then
                    local indRow = entry.Individual and GameInfo.GreatPersonIndividuals[entry.Individual] or nil
                    local indName = indRow and indRow.GreatPersonIndividualType or "NONE"
                    local indEra = indRow and (indRow.EraType or "NONE") or "NONE"
                    local cost = entry.Cost or 0
                    local ours, ourPT, canRec = 0, 0, false
                    pcall(function()
                        ours = p:GetGreatPeoplePoints():GetPointsTotal(entry.Class) or 0
                        ourPT = p:GetGreatPeoplePoints():GetPointsPerTurn(entry.Class) or 0
                    end)
                    pcall(function()
                        if entry.Individual then canRec = gp:CanRecruitPerson(pID, entry.Individual) end
                    end)
                    local topLbl, topPts, topPT = "NONE", 0, 0
                    for op = 0, 62 do
                        if op ~= pID and Players[op] and Players[op]:IsMajor() and Players[op]:IsAlive() then
                            local pts, ppt = 0, 0
                            pcall(function()
                                pts = Players[op]:GetGreatPeoplePoints():GetPointsTotal(entry.Class) or 0
                                ppt = Players[op]:GetGreatPeoplePoints():GetPointsPerTurn(entry.Class) or 0
                            end)
                            if pts > topPts then
                                topPts, topPT = pts, ppt
                                if dip and dip:HasMet(op) then
                                    topLbl = "P" .. tostring(op) .. "_" .. tostring(PlayerConfigurations[op]:GetCivilizationTypeName()):gsub("CIVILIZATION_", "")
                                else
                                    topLbl = "UNMET"
                                end
                            end
                        end
                    end
                    print(string.format("SNAP_GP|%s|%s|%s|%d|%.1f|%.1f|%s|%s|%.1f|%.1f",
                        clsRow.GreatPersonClassType:gsub("GREAT_PERSON_CLASS_", ""),
                        safe(indName):gsub("GREAT_PERSON_INDIVIDUAL_", ""),
                        safe(indEra):gsub("ERA_", ""),
                        cost, ours, ourPT, tostring(canRec), safe(topLbl), topPts, topPT))
                end
            end
        end
    end
end)

-- Visible non-player units (strictly vis:IsVisible)
if vis then
    for pid = 0, 63 do
        if pid ~= pID and Players[pid] and Players[pid]:IsAlive() then
            for _, eu in Players[pid]:GetUnits():Members() do
                local ex, ey = eu:GetX(), eu:GetY()
                if ex >= 0 and ey >= 0 and vis:IsVisible(ex, ey) then
                    local eui = GameInfo.Units[eu:GetType()]
                    local uType = eui and eui.UnitType or "UNKNOWN"
                    local tag = "P" .. tostring(pid)
                    if pid == 63 then
                        tag = string.find(uType, "ZOMBIE") and "ZOMBIE" or "BARB"
                    elseif Players[pid]:IsMajor() then
                        tag = "P" .. tostring(pid) .. "_" .. tostring(PlayerConfigurations[pid]:GetCivilizationTypeName()):gsub("CIVILIZATION_", "")
                    else
                        tag = "CS" .. tostring(pid)
                    end
                    local minD = 99
                    for _, cc in ipairs(cityCoords) do
                        local d = Map.GetPlotDistance(ex, ey, cc[1], cc[2])
                        if d < minD then minD = d end
                    end
                    print(string.format("SNAP_VIS_UNIT|%d|%s|%s|%d|%d|%d|%d|%d",
                        pid, safe(tag), safe(uType), ex, ey,
                        eu:GetMaxDamage() - eu:GetDamage(), eu:GetMaxDamage(), minD))
                end
            end
        end
    end

    -- Revealed Barbarian Clans across full revealed map (with BarbarianManager & CanStartPlayerOperation)
    pcall(function()
        local campImp = GameInfo.Improvements["IMPROVEMENT_BARBARIAN_CAMP"]
        if campImp then
            local campIdx = campImp.Index
            local mapW, mapH = Map.GetGridSize()
            local bm = Game.GetBarbarianManager and Game.GetBarbarianManager() or nil
            local function cleanLoc(txt)
                local s = tostring(txt or "")
                s = s:gsub("%[ICON_[^%]]+%]", ""):gsub("%[COLOR:[^%]]+%]", ""):gsub("%[ENDCOLOR%]", ""):gsub("%[NEWLINE%]", " ")
                return (safe(s):gsub("%s+", " "):gsub("^%s+", ""):gsub("%s+$", ""))
            end
            for py = 0, mapH - 1 do
                for px = 0, mapW - 1 do
                    if vis:IsRevealed(px, py) then
                        local plot = Map.GetPlot(px, py)
                        if plot and plot:GetImprovementType() == campIdx then
                            local minD = 99
                            for _, cc in ipairs(cityCoords) do
                                local d = Map.GetPlotDistance(px, py, cc[1], cc[2])
                                if d < minD then minD = d end
                            end
                            print(string.format("SNAP_BARB_CAMP|%d|%d|%d|%s",
                                px, py, minD, tostring(vis:IsVisible(px, py))))
                            if bm then
                                local tIdx = -1
                                pcall(function() tIdx = bm:GetTribeIndexAtLocation(px, py) end)
                                if tIdx and tIdx >= 0 then
                                    local tName, tType = "CLAN_" .. tostring(tIdx), "UNKNOWN"
                                    local cPts, cReq, cPct, bribeRem, incSrc, incTgt = -1, 0, 0, 0, -1, -1
                                    pcall(function()
                                        local nt = bm:GetTribeNameType(tIdx)
                                        if nt and GameInfo.BarbarianTribeNames and GameInfo.BarbarianTribeNames[nt] then
                                            tName = Locale.Lookup(GameInfo.BarbarianTribeNames[nt].TribeDisplayName)
                                        end
                                        local tt = bm:GetTribeType(tIdx)
                                        if tt and GameInfo.BarbarianTribes and GameInfo.BarbarianTribes[tt] then
                                            tType = GameInfo.BarbarianTribes[tt].TribeType
                                        end
                                        cPts = bm:GetTribeConversionPoints(tIdx) or -1
                                        cReq = bm:GetTribeConversionPointsRequired(tIdx) or 0
                                        if bm.GetTribeConversionPercent then cPct = bm:GetTribeConversionPercent(tIdx) or 0 end
                                        if bm.GetTribeBribeTurnsRemaining then bribeRem = bm:GetTribeBribeTurnsRemaining(tIdx, pID) or 0 end
                                        if bm.GetTribeInciteSourcePlayer then incSrc = bm:GetTribeInciteSourcePlayer(tIdx) or -1 end
                                        if bm.GetTribeInciteTargetPlayer then incTgt = bm:GetTribeInciteTargetPlayer(tIdx) or -1 end
                                    end)
                                    local bHire, bBribe, bRansom, bIncite = false, false, false, false
                                    local hireDesc = ""
                                    pcall(function()
                                        local tp = { [PlayerOperations.PARAM_PLOT_ONE] = plot:GetIndex() }
                                        local hRes
                                        bHire, hRes = UI.CanStartPlayerOperation(pID, PlayerOperations.HIRE_CLAN, tp, false)
                                        if hRes and PlayerOperationResults and hRes[PlayerOperationResults.ADDITIONAL_DESCRIPTION] then
                                            local buf = {}
                                            for _, v in ipairs(hRes[PlayerOperationResults.ADDITIONAL_DESCRIPTION]) do
                                                table.insert(buf, cleanLoc(Locale.Lookup(v)))
                                            end
                                            hireDesc = table.concat(buf, " ")
                                        end
                                        bBribe = UI.CanStartPlayerOperation(pID, PlayerOperations.BRIBE_CLAN, tp, false) and true or false
                                        bRansom = UI.CanStartPlayerOperation(pID, PlayerOperations.RANSOM_CLAN, tp, false) and true or false
                                        bIncite = UI.CanStartPlayerOperation(pID, PlayerOperations.INCITE_CLAN, tp, false) and true or false
                                    end)
                                    print(string.format("SNAP_CLAN|%d|%d|%d|%s|%s|%d|%d|%d|%d|%d|%d|%d|%s|%s|%s|%s|%s",
                                        tIdx, px, py, safe(tName), safe(tType), minD,
                                        cPts, cReq, cPct, bribeRem, incSrc, incTgt,
                                        tostring(bHire), tostring(bBribe), tostring(bRansom), tostring(bIncite),
                                        safe(hireDesc):sub(1, 140)))
                                end
                            end
                        end
                    end
                end
            end
        end
    end)
end

-- Owned Plots Scan: Pillaged Improvements, Unimproved Resources, Mineable Hills, Monopolies, Eurekas, Air Bases
pcall(function()
    local pr = p:GetResources()
    local seenOwned = {}
    local impCounts = {}
    local hasIronMine, hasCoalMine = false, false
    local ownedParks, ownedArtifacts = 0, 0
    local cityHasIndustry = {}
    local existingIndustries = {}
    local improvedLuxPlots = {}
    local bldgCounts = {}
    local distCounts = {}
    local appRow = GameInfo.Technologies["TECH_APPRENTICESHIP"]
    local hasApp = appRow and tech:HasTech(appRow.Index) or false
    local mineableEmitted = 0

    for _, c in p:GetCities():Members() do
        local cid = c:GetID()
        local cx, cy = c:GetX(), c:GetY()
        -- Count districts & buildings for Babylon Eurekas + check Product Slots & Artifacts
        pcall(function()
            for _, d in c:GetDistricts():Members() do
                local dRow = GameInfo.Districts[d:GetType()]
                if dRow then
                    distCounts[dRow.DistrictType] = (distCounts[dRow.DistrictType] or 0) + 1
                    if dRow.DistrictType == "DISTRICT_AERODROME" or dRow.DistrictType == "DISTRICT_CITY_CENTER" then
                        local cap = d.GetAirSlots and (d:GetAirSlots() or 0) or 0
                        if cap > 0 then
                            local used = 0
                            if d.GetAirUnits then
                                local okA, tA = d:GetAirUnits()
                                if okA and tA then used = #tA end
                            end
                            print(string.format("SNAP_AIR_BASE|%s|%d|%d|%d|%s|%d|%d",
                                dRow.DistrictType, d:GetX(), d:GetY(), pID, tostring(d:IsPillaged()), used, cap))
                        end
                    end
                end
            end
        end)
        pcall(function()
            local cb = c:GetBuildings()
            if cb then
                for _, bn in ipairs({"BUILDING_WATER_MILL", "BUILDING_PALGUM", "BUILDING_ARMORY", "BUILDING_WORKSHOP", "BUILDING_BANK", "BUILDING_SHIPYARD", "BUILDING_COAL_POWER_PLANT"}) do
                    local br = GameInfo.Buildings[bn]
                    if br and cb:HasBuilding(br.Index) then
                        bldgCounts[bn] = (bldgCounts[bn] or 0) + 1
                    end
                end
                for br in GameInfo.Buildings() do
                    if cb:HasBuilding(br.Index) then
                        local nSlots = cb.GetNumGreatWorkSlots and (cb:GetNumGreatWorkSlots(br.Index) or 0) or 0
                        if nSlots > 0 then
                            local prodSlots, prodUsed = 0, 0
                            for s = 0, nSlots - 1 do
                                local gwIdx = cb:GetGreatWorkInSlot(br.Index, s)
                                local sTypeIdx = cb.GetGreatWorkSlotType and cb:GetGreatWorkSlotType(br.Index, s) or -1
                                local sRow = sTypeIdx and sTypeIdx >= 0 and GameInfo.GreatWorkSlotTypes[sTypeIdx] or nil
                                if sRow and sRow.GreatWorkSlotType == "GREATWORKSLOT_PRODUCT" then
                                    prodSlots = prodSlots + 1
                                    if gwIdx and gwIdx >= 0 then prodUsed = prodUsed + 1 end
                                end
                                if gwIdx and gwIdx >= 0 then
                                    local gwType = cb:GetGreatWorkTypeFromIndex(gwIdx)
                                    local gwRow = gwType and GameInfo.GreatWorks[gwType] or nil
                                    if gwRow and gwRow.GreatWorkObjectType == "GREATWORKOBJECT_ARTIFACT" then
                                        ownedArtifacts = ownedArtifacts + 1
                                    end
                                end
                            end
                            if prodSlots > 0 then
                                print(string.format("SNAP_PRODUCT_SLOTS|%d|%s|%d|%d", cid, br.BuildingType, prodUsed, prodSlots))
                            end
                        end
                    end
                end
            end
        end)

        -- Owned city plots
        local plots = Map.GetCityPlots and Map.GetCityPlots():GetPurchasedPlots(c) or {}
        for _, pidx in ipairs(plots) do
            seenOwned[pidx] = true
            local pl = Map.GetPlotByIndex(pidx)
            if pl then
                local px, py = pl:GetX(), pl:GetY()
                local impIdx = pl:GetImprovementType()
                local impRow = (impIdx and impIdx >= 0) and GameInfo.Improvements[impIdx] or nil
                local impType = impRow and impRow.ImprovementType or "NONE"
                local isPill = pl:IsImprovementPillaged() and true or false
                local rPill = pl:IsRoutePillaged() and true or false
                local resIdx = pl:GetResourceType()
                local resRow = (resIdx and resIdx >= 0) and GameInfo.Resources[resIdx] or nil
                local resVis = (resRow ~= nil) and pr and pr:IsResourceVisible(resRow.Hash)
                local resType = resVis and resRow.ResourceType or "NONE"
                local resClass = resVis and (resRow.ResourceClassType or "") or ""
                local distIdx = pl:GetDistrictType()

                if pl.IsNationalPark and pl:IsNationalPark() then ownedParks = ownedParks + 1 end

                if impType ~= "NONE" then
                    if isPill then
                        print(string.format("SNAP_PILLAGED_IMP|%d|%d|%d|%d|%s|%s|%s",
                            px, py, pID, cid, impType, resType, tostring(rPill)))
                    else
                        impCounts[impType] = (impCounts[impType] or 0) + 1
                        if impType == "IMPROVEMENT_MINE" and resType == "RESOURCE_IRON" then hasIronMine = true end
                        if impType == "IMPROVEMENT_MINE" and resType == "RESOURCE_COAL" then hasCoalMine = true end
                        if impType == "IMPROVEMENT_INDUSTRY" or impType == "IMPROVEMENT_CORPORATION" then
                            cityHasIndustry[cid] = true
                            if resType ~= "NONE" then
                                existingIndustries[resType] = {x=px, y=py, cid=cid, is_corp=(impType == "IMPROVEMENT_CORPORATION")}
                            end
                        elseif resClass == "RESOURCECLASS_LUXURY" then
                            improvedLuxPlots[resType] = improvedLuxPlots[resType] or {}
                            table.insert(improvedLuxPlots[resType], {x=px, y=py, cid=cid})
                        end
                    end
                    if impType == "IMPROVEMENT_AIRSTRIP" then
                        local airUnits = pl.GetAirUnits and (pl:GetAirUnits() or {}) or {}
                        print(string.format("SNAP_AIR_BASE|IMPROVEMENT_AIRSTRIP|%d|%d|%d|%s|%d|3",
                            px, py, pID, tostring(isPill), #airUnits))
                    end
                elseif rPill then
                    print(string.format("SNAP_PILLAGED_IMP|%d|%d|%d|%d|ROUTE_ONLY|%s|true",
                        px, py, pID, cid, resType))
                end

                if resVis and (resClass == "RESOURCECLASS_LUXURY" or resClass == "RESOURCECLASS_STRATEGIC")
                   and impType == "NONE" and (not distIdx or distIdx < 0) then
                    print(string.format("SNAP_UNIMPROVED_RES|%d|%d|%d|%s|%s",
                        px, py, cid, resType, (resClass:gsub("RESOURCECLASS_", ""))))
                end

                if (not hasApp) and mineableEmitted < 12 and pl:IsHills() and (not pl:IsNaturalWonder())
                   and impType == "NONE" and (not distIdx or distIdx < 0) then
                    print(string.format("SNAP_MINEABLE_HILL|%d|%d|%d|true|0", px, py, cid))
                    mineableEmitted = mineableEmitted + 1
                end
            end
        end

        -- Ring-2/3 buyable non-Wonder Hills while Apprenticeship is not yet unlocked
        if not hasApp then
            pcall(function()
                local cg = c:GetGold()
                local mapW, mapH = Map.GetGridSize()
                for dx = -3, 3 do
                    for dy = -3, 3 do
                        local px = (cx + dx) % mapW
                        local py = cy + dy
                        if py >= 0 and py < mapH and Map.GetPlotDistance(cx, cy, px, py) <= 3 then
                            local pl = Map.GetPlot(px, py)
                            if pl and pl:GetOwner() == -1 and vis and vis:IsRevealed(px, py)
                               and pl:IsHills() and (not pl:IsNaturalWonder()) and pl:GetDistrictType() < 0 then
                                local cost = cg and cg:GetPlotPurchaseCost(pl:GetIndex()) or 0
                                if cost and cost > 0 and cost < 9999 and mineableEmitted < 18 then
                                    print(string.format("SNAP_MINEABLE_HILL|%d|%d|%d|false|%d", px, py, cid, cost))
                                    mineableEmitted = mineableEmitted + 1
                                end
                            end
                        end
                    end
                end
            end)
        end
    end

    -- Neutral / outside-border Airstrips & Forts within 10 tiles of our cities/units
    pcall(function()
        local airImp = GameInfo.Improvements["IMPROVEMENT_AIRSTRIP"]
        local fortImp = GameInfo.Improvements["IMPROVEMENT_FORT"]
        local airIdx = airImp and airImp.Index or -99
        local fortIdx = fortImp and fortImp.Index or -99
        local seenNeutral = {}
        local mapW, mapH = Map.GetGridSize()
        local anchors = {}
        for _, cc in ipairs(cityCoords) do table.insert(anchors, {cc[1], cc[2]}) end
        for _, uc in ipairs(unitCoords) do table.insert(anchors, {uc[1], uc[2]}) end
        for _, a in ipairs(anchors) do
            for dx = -10, 10 do
                for dy = -10, 10 do
                    local px = (a[1] + dx) % mapW
                    local py = a[2] + dy
                    if py >= 0 and py < mapH then
                        local pl = Map.GetPlot(px, py)
                        if pl then
                            local pidx = pl:GetIndex()
                            if not seenOwned[pidx] and not seenNeutral[pidx] then
                                seenNeutral[pidx] = true
                                if vis and vis:IsRevealed(px, py) then
                                    local impIdx = pl:GetImprovementType()
                                    if impIdx == airIdx then
                                        local airUnits = pl.GetAirUnits and (pl:GetAirUnits() or {}) or {}
                                        print(string.format("SNAP_AIR_BASE|IMPROVEMENT_AIRSTRIP|%d|%d|%d|%s|%d|3",
                                            px, py, pl:GetOwner(), tostring(pl:IsImprovementPillaged()), #airUnits))
                                        if pl:IsImprovementPillaged() then
                                            print(string.format("SNAP_PILLAGED_IMP|%d|%d|%d|-1|IMPROVEMENT_AIRSTRIP|NONE|false",
                                                px, py, pl:GetOwner()))
                                        end
                                    elseif impIdx == fortIdx and pl:GetOwner() == -1 and pl:IsImprovementPillaged() then
                                        print(string.format("SNAP_PILLAGED_IMP|%d|%d|-1|-1|IMPROVEMENT_FORT|NONE|false", px, py))
                                    end
                                end
                            end
                        end
                    end
                end
            end
        end
    end)

    -- Monopolies & Corporations Opportunities (Game.GetEconomicManager)
    pcall(function()
        if Game.GetEconomicManager then
            local econ = Game.GetEconomicManager()
            if econ then
                local mapRes = econ:GetMapResources() or {}
                local curRow = GameInfo.Technologies["TECH_CURRENCY"]
                local ecoRow = GameInfo.Technologies["TECH_ECONOMICS"]
                local hasCur = curRow and tech:HasTech(curRow.Index) or false
                local hasEco = ecoRow and tech:HasTech(ecoRow.Index) or false
                for row in GameInfo.Resources() do
                    if row.ResourceClassType == "RESOURCECLASS_LUXURY" then
                        local mTot = mapRes[row.Index] or 0
                        if mTot > 0 then
                            local ctrl = econ:GetNumControlledResources(pID, row.Index) or 0
                            local monoPid = econ:GetResourceMonopolyPlayer(row.Index) or -1
                            local ex = existingIndustries[row.ResourceType]
                            if hasCur and ctrl >= 2 and not ex and improvedLuxPlots[row.ResourceType] then
                                for _, cand in ipairs(improvedLuxPlots[row.ResourceType]) do
                                    if not cityHasIndustry[cand.cid] then
                                        print(string.format("SNAP_MONO_OPP|INDUSTRY_READY|%s|%d|%d|%d|%d|%d|-1|OUR",
                                            row.ResourceType, ctrl, mTot, cand.cid, cand.x, cand.y))
                                        break
                                    end
                                end
                            end
                            if hasEco and ctrl >= 3 and ex and not ex.is_corp then
                                print(string.format("SNAP_MONO_OPP|CORP_READY|%s|%d|%d|%d|%d|%d|-1|OUR",
                                    row.ResourceType, ctrl, mTot, ex.cid, ex.x, ex.y))
                            end
                            if monoPid >= 0 then
                                local mCtrl = econ:GetNumControlledResources(monoPid, row.Index) or 0
                                local mLbl = (monoPid == pID or (dip and dip:HasMet(monoPid)))
                                    and tostring(PlayerConfigurations[monoPid]:GetCivilizationTypeName()):gsub("CIVILIZATION_", "")
                                    or ("UNMET_" .. tostring(monoPid))
                                print(string.format("SNAP_MONO_OPP|MONOPOLY_WATCH|%s|%d|%d|-1|-1|-1|%d|%s",
                                    row.ResourceType, mCtrl, mTot, monoPid, safe(mLbl)))
                            end
                        end
                    end
                end
            end
        end
    end)

    -- Babylon Critical Eurekas Watchlist (22 SQLite-verified triggers)
    pcall(function()
        local parkTiles = 0
        pcall(function()
            if Game.GetNationalParks then
                local pt = Game.GetNationalParks():GetPossibleParkTiles(pID)
                parkTiles = pt and #pt or 0
            end
        end)
        local wmOrPalgum = (bldgCounts["BUILDING_WATER_MILL"] or 0) + (bldgCounts["BUILDING_PALGUM"] or 0)
        local watchlist = {
            {"TECH_THE_WHEEL", impCounts["IMPROVEMENT_MINE"] or 0, 1, "1_Mine"},
            {"TECH_APPRENTICESHIP", impCounts["IMPROVEMENT_MINE"] or 0, 3, "3_Mines"},
            {"TECH_HORSEBACK_RIDING", impCounts["IMPROVEMENT_PASTURE"] or 0, 1, "1_Pasture"},
            {"TECH_MASONRY", impCounts["IMPROVEMENT_QUARRY"] or 0, 1, "1_Quarry"},
            {"TECH_IRON_WORKING", hasIronMine and 1 or 0, 1, "Mine_Iron"},
            {"TECH_CONSTRUCTION", wmOrPalgum, 1, "Palgum_or_WaterMill"},
            {"TECH_MASS_PRODUCTION", impCounts["IMPROVEMENT_LUMBER_MILL"] or 0, 1, "1_LumberMill"},
            {"TECH_SHIPBUILDING", unitCounts["UNIT_GALLEY"] or 0, 2, "2_Galleys"},
            {"TECH_MACHINERY", unitCounts["UNIT_ARCHER"] or 0, 3, "3_Archers"},
            {"TECH_METAL_CASTING", unitCounts["UNIT_CROSSBOWMAN"] or 0, 2, "2_Crossbowmen"},
            {"TECH_SIEGE_TACTICS", unitCounts["UNIT_TREBUCHET"] or 0, 2, "2_Trebuchets"},
            {"TECH_MILITARY_ENGINEERING", distCounts["DISTRICT_AQUEDUCT"] or 0, 1, "1_Aqueduct"},
            {"TECH_GUNPOWDER", bldgCounts["BUILDING_ARMORY"] or 0, 1, "1_Armory"},
            {"TECH_INDUSTRIALIZATION", bldgCounts["BUILDING_WORKSHOP"] or 0, 2, "2_Workshops"},
            {"TECH_ECONOMICS", bldgCounts["BUILDING_BANK"] or 0, 2, "2_Banks"},
            {"TECH_BALLISTICS", impCounts["IMPROVEMENT_FORT"] or 0, 2, "2_Forts"},
            {"TECH_STEAM_POWER", bldgCounts["BUILDING_SHIPYARD"] or 0, 2, "2_Shipyards"},
            {"TECH_REFINING", bldgCounts["BUILDING_COAL_POWER_PLANT"] or 0, 1, "1_CoalPowerPlant"},
            {"TECH_STEEL", (hasCoalMine and 1 or 0) + ((unitCounts["UNIT_IRONCLAD"] or 0) >= 1 and 1 or 0), 2, "CoalMine+Ironclad"},
            {"TECH_ADVANCED_FLIGHT", unitCounts["UNIT_BIPLANE"] or 0, 2, "2_Biplanes"},
            {"TECH_RADIO", ownedParks > 0 and 1 or 0, 1, "NatPark(availTiles=" .. tostring(parkTiles) .. ")"},
            {"TECH_COMBUSTION", ownedArtifacts > 0 and 1 or 0, 1, "1_Artifact"},
        }
        for _, w in ipairs(watchlist) do
            local tRow = GameInfo.Technologies[w[1]]
            if tRow and not tech:HasTech(tRow.Index) then
                local boosted = tech.HasBoostBeenTriggered and tech:HasBoostBeenTriggered(tRow.Index) or false
                local canB = tech.CanTriggerBoost and tech:CanTriggerBoost(tRow.Index) or false
                print(string.format("SNAP_EUREKA|%s|%s|%s|%d|%d|%s",
                    w[1], tostring(boosted), tostring(canB), w[2], w[3], safe(w[4])))
            end
        end
    end)
end)

-- Zombie Defense Global State
pcall(function()
    local deaths = -1
    if Game.GetProperty then
        local d = Game:GetProperty("GAME_NUMBER_OF_ZOMBIE_DEATHS")
        if d ~= nil then deaths = tonumber(d) or 0 end
    end
    local visZ, minZD = 0, 99
    if vis and Players[63] and Players[63]:IsAlive() then
        for _, zu in Players[63]:GetUnits():Members() do
            local zx, zy = zu:GetX(), zu:GetY()
            if zx >= 0 and zy >= 0 and vis:IsVisible(zx, zy) then
                local zui = GameInfo.Units[zu:GetType()]
                if zui and string.find(zui.UnitType or "", "ZOMBIE") then
                    visZ = visZ + 1
                    for _, cc in ipairs(cityCoords) do
                        local dist = Map.GetPlotDistance(zx, zy, cc[1], cc[2])
                        if dist < minZD then minZD = dist end
                    end
                end
            end
        end
    end
    local majorSlots = 0
    for pid = 0, 62 do
        if Players[pid] and Players[pid]:IsMajor() then majorSlots = majorSlots + 1 end
    end
    local scale = 8.0 / math.max(1, majorSlots)
    local estCS = deaths >= 0 and (20 + math.floor(0.5 * deaths * scale)) or 20
    print(string.format("SNAP_ZOMBIE|%d|%d|%d|%d", deaths, estCS, visZ, minZD))
end)

-- Victory Race Monitor (mirrors official WorldRankings screen)
pcall(function()
    local totalLY = 50
    pcall(function() totalLY = p:GetStats():GetScienceVictoryPointsTotalNeeded() or 50 end)
    local spRow = GameInfo.Districts["DISTRICT_SPACEPORT"]
    local spIdx = spRow and spRow.Index or -1
    local spaceProjs = {
        "PROJECT_LAUNCH_EARTH_SATELLITE",
        "PROJECT_LAUNCH_MOON_LANDING",
        "PROJECT_LAUNCH_MARS_BASE",
        "PROJECT_LAUNCH_EXOPLANET_EXPEDITION",
    }
    for i = 0, 62 do
        local op = Players[i]
        if op and op:IsAlive() and op:IsMajor() then
            local isSelf = (i == pID)
            local isMet = isSelf or (dip and dip:HasMet(i))
            local label = isMet and tostring(PlayerConfigurations[i]:GetCivilizationTypeName()):gsub("CIVILIZATION_", "") or ("UNMET_" .. tostring(i))
            local ps = op:GetStats()
            local pc = op:GetCulture()
            local pt = op:GetTechs()
            local ly = (ps and ps.GetScienceVictoryPoints) and (ps:GetScienceVictoryPoints() or 0) or 0
            local lyPT = (ps and ps.GetScienceVictoryPointsPerTurn) and (ps:GetScienceVictoryPointsPerTurn() or 0) or 0
            local dvp = (ps and ps.GetDiplomaticVictoryPoints) and (ps:GetDiplomaticVictoryPoints() or 0) or 0
            local tour = (pc and pc.GetTouristsTo) and (pc:GetTouristsTo() or 0) or 0
            local stay = (pc and pc.GetStaycationers) and (pc:GetStaycationers() or 0) or 0
            local techCnt = 0
            if pt then for row in GameInfo.Technologies() do if pt:HasTech(row.Index) then techCnt = techCnt + 1 end end end
            local sciPT = (isMet and pt) and (pt:GetScienceYield() or 0) or 0
            local culPT = (isMet and pc) and (pc:GetCultureYield() or 0) or 0
            local cityCnt = isMet and op:GetCities():GetCount() or 0
            local spCnt = 0
            local spCoords = {}
            if spIdx >= 0 then
                for _, oc in op:GetCities():Members() do
                    if oc:GetDistricts():HasDistrict(spIdx) then
                        local isRev = vis and vis:IsRevealed(oc:GetX(), oc:GetY())
                        if isMet or isRev then
                            spCnt = spCnt + 1
                        end
                        if isRev then
                            table.insert(spCoords, string.format("%s(%d,%d)", safe(Locale.Lookup(oc:GetName())), oc:GetX(), oc:GetY()))
                        end
                    end
                end
            end
            local stage = 0
            for idxP, pn in ipairs(spaceProjs) do
                local prRow = GameInfo.Projects[pn]
                if prRow and ps and ps.GetNumProjectsAdvanced and (ps:GetNumProjectsAdvanced(prRow.Index) or 0) > 0 then
                    stage = idxP
                end
            end
            print(string.format("SNAP_VICTORY|%d|%s|%d|%d|%.1f|%.1f|%d|%d|%d|%d|%d|%d|%d|%d|%s",
                i, safe(label), cityCnt, techCnt, sciPT, culPT,
                stay, tour, ly, totalLY, lyPT, dvp, stage, spCnt, table.concat(spCoords, ";")))
        end
    end
end)

-- Blockers & CanEndTurn
pcall(function()
    local list = NotificationManager.GetList(pID)
    if list then
        for _, nid in ipairs(list) do
            local e = NotificationManager.Find(pID, nid)
            if e and not e:IsDismissed() then
                local bt = e:GetEndTurnBlocking()
                if bt and bt ~= 0 then
                    local tn = "BLK_" .. tostring(bt)
                    for k, v in pairs(EndTurnBlockingTypes) do if v == bt then tn = k; break end end
                    print("SNAP_BLOCKER|" .. safe(tn) .. "|" .. safe(e:GetMessage()))
                end
            end
        end
    end
    print("SNAP_CAN_END|" .. tostring(UI.CanEndTurn()))
end)
'''

POPUP_STATES = [
    "NaturalWonderPopup",
    "NaturalDisasterPopup",
    "WorldCrisisPopup",
    "TechCivicCompletedPopup",
    "BoostUnlockedPopup",
    "EraCompletePopup",
    "EraReviewPopup",
    "HistoricMoments",
    "WonderBuiltPopup",
    "ProjectBuiltPopup",
    "GreatWorkShowcase",
    "RockBandMoviePopup",
    "RockBandPopup",
    "EventPopup",
    "EspionagePopup",
    "GlobalResourcePopup",
    "AdvisorPopup",
    "HeroesPopup",
    "CreateCorporationPopup",
    "TreatWithTribePopup",
    "WorldCongressIntro",
    "WorldCongressBetweenTurns",
    "InGamePopup",
    "DiplomacyActionView",
    "DiplomacyDealView",
]

CHECK_BLOCKERS_ONLY_LUA = r'''
local me = Game.GetLocalPlayer()
local list = NotificationManager.GetList(me)
local hasHard, hasUnitBlk = false, false
if list then
    for _, nid in ipairs(list) do
        local e = NotificationManager.Find(me, nid)
        if e and not e:IsDismissed() then
            local bt = e:GetEndTurnBlocking()
            if bt and bt ~= 0 then
                local tn = "BLK_" .. tostring(bt)
                for k, v in pairs(EndTurnBlockingTypes) do if v == bt then tn = k; break end end
                if tn == "ENDTURN_BLOCKING_UNITS" then
                    hasUnitBlk = true
                else
                    hasHard = true
                    print("HARD_BLK|" .. tn .. "|" .. tostring(e:GetMessage()))
                end
            end
        end
    end
end
if hasHard then
    print("CHECK_STATUS|HARD_BLOCKER")
elseif hasUnitBlk then
    print("CHECK_STATUS|UNITS_UNMOVED")
else
    print("CHECK_STATUS|READY_NOW")
end
'''

FORTIFY_REMAINING_LUA = r'''
local me = Game.GetLocalPlayer()
local p = Players[me]
local cnt = 0
for _, u in p:GetUnits():Members() do
    if u:GetX() >= 0 and u:GetY() >= 0 and u:GetMovesRemaining() > 0 then
        local ui = GameInfo.Units[u:GetType()]
        if ui.Combat > 0 or ui.RangedCombat > 0 then
            UnitManager.RequestOperation(u, UnitOperationTypes.FORTIFY)
            cnt = cnt + 1
        elseif UnitOperationTypes.SLEEP then
            UnitManager.RequestOperation(u, UnitOperationTypes.SLEEP)
            cnt = cnt + 1
        end
    end
end
print("CHECK_STATUS|FORTIFIED|" .. tostring(cnt))
'''

FASTSTEP_CHECK_LUA = r'''
local me = Game.GetLocalPlayer()
local p = Players[me]
local dip = p:GetDiplomacy()
local treas = p:GetTreasury()
local vis = PlayersVisibility[me]
local reasons = {}

-- 1. Hard blockers & queued diplomacy
local list = NotificationManager.GetList(me)
if list then
    for _, nid in ipairs(list) do
        local e = NotificationManager.Find(me, nid)
        if e and not e:IsDismissed() then
            local bt = e:GetEndTurnBlocking()
            if bt and bt ~= 0 then
                local tn = "BLK_" .. tostring(bt)
                for k, v in pairs(EndTurnBlockingTypes) do if v == bt then tn = k; break end end
                if tn ~= "ENDTURN_BLOCKING_UNITS" then
                    table.insert(reasons, "HARD_BLK:" .. tn)
                end
            end
        end
    end
end
pcall(function()
    if DiplomacyManager.HasQueuedSession and DiplomacyManager.HasQueuedSession(me) then
        table.insert(reasons, "QUEUED_DIP")
    end
end)
pcall(function()
    if p:GetCities():GetNextCapturedCity() ~= nil then
        table.insert(reasons, "CAPTURED_CITY_PENDING")
    end
end)
pcall(function()
    local g = treas:GetGoldBalance()
    local gpt = treas:GetGoldYield() - treas:GetTotalMaintenance()
    if g < 100 and gpt < 0 then
        table.insert(reasons, "LOW_GOLD_DEFICIT")
    end
end)
if dip then
    for pid = 0, 62 do
        if pid ~= me and Players[pid] and Players[pid]:IsAlive() and dip:IsAtWarWith(pid) then
            table.insert(reasons, "AT_WAR:P" .. tostring(pid))
            break
        end
    end
end

-- 2. Friendly units: idle unqueued moves or HP < 100
local anchors = {}
for _, u in p:GetUnits():Members() do
    local ux, uy = u:GetX(), u:GetY()
    if ux >= 0 and uy >= 0 then
        table.insert(anchors, {ux, uy})
        if u:GetDamage() > 0 then
            table.insert(reasons, "UNIT_WOUNDED:" .. tostring(u:GetID()))
        end
        if u:GetMovesRemaining() > 0 then
            local qDest = -1
            pcall(function() qDest = UnitManager.GetQueuedDestination(u) or -1 end)
            if qDest < 0 then
                local ui = GameInfo.Units[u:GetType()]
                table.insert(reasons, "UNIT_READY:" .. (ui and ui.UnitType or tostring(u:GetID())))
            end
        end
    end
end

-- 3. Friendly cities damaged
for _, c in p:GetCities():Members() do
    table.insert(anchors, {c:GetX(), c:GetY()})
    pcall(function()
        local cc = c:GetDistricts():GetDistrictByIndex(0)
        if cc and cc:GetDamage(DefenseTypes.DISTRICT_GARRISON) > 0 then
            table.insert(reasons, "CITY_DAMAGED:" .. tostring(c:GetID()))
        end
    end)
end

-- 4. Met players list
local metList = {}
if dip then
    for i = 0, 62 do
        if i ~= me and Players[i] and Players[i]:IsAlive() and dip:HasMet(i) then
            table.insert(metList, tostring(i))
        end
    end
end
print("FS_MET|" .. table.concat(metList, ","))

-- 5. Any visible non-player units
if vis then
    for pid = 0, 63 do
        if pid ~= me and Players[pid] and Players[pid]:IsAlive() then
            for _, eu in Players[pid]:GetUnits():Members() do
                local ex, ey = eu:GetX(), eu:GetY()
                if ex >= 0 and ey >= 0 and vis:IsVisible(ex, ey) then
                    local eui = GameInfo.Units[eu:GetType()]
                    table.insert(reasons, "VIS_UNIT:P" .. tostring(pid) .. ":" .. (eui and eui.UnitType or "?"))
                    break
                end
            end
        end
    end

    pcall(function()
        local campImp = GameInfo.Improvements["IMPROVEMENT_BARBARIAN_CAMP"]
        local hutImp = GameInfo.Improvements["IMPROVEMENT_GOODY_HUT"]
        local campIdx = campImp and campImp.Index or -99
        local hutIdx = hutImp and hutImp.Index or -99
        local mapW, mapH = Map.GetGridSize()
        local seen = {}
        for _, a in ipairs(anchors) do
            for dx = -6, 6 do
                for dy = -6, 6 do
                    local px = (a[1] + dx) % mapW
                    local py = a[2] + dy
                    if py >= 0 and py < mapH then
                        local plot = Map.GetPlot(px, py)
                        if plot then
                            local pidx = plot:GetIndex()
                            if not seen[pidx] then
                                seen[pidx] = true
                                if vis:IsVisible(px, py) then
                                    local imp = plot:GetImprovementType()
                                    if imp == campIdx then
                                        table.insert(reasons, string.format("VIS_BARB_CAMP:(%d,%d)", px, py))
                                    elseif imp == hutIdx then
                                        table.insert(reasons, string.format("VIS_GOODY_HUT:(%d,%d)", px, py))
                                    end
                                    if plot:IsNaturalWonder() then
                                        table.insert(reasons, string.format("VIS_NAT_WONDER:(%d,%d)", px, py))
                                    end
                                end
                            end
                        end
                    end
                end
            end
        end
    end)
end

if not UI.CanEndTurn() then
    table.insert(reasons, "CANNOT_END_TURN")
end

print("FS_REASONS|" .. table.concat(reasons, ","))
'''


def read_lua_file(path):
    """Read a UTF-8 Lua file, stripping any accidental UTF-8 BOM."""
    with open(path, "r", encoding="utf-8-sig") as f:
        return f.read()


def _atomic_write_json(path, data):
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def _write_heartbeat(cmd_name, state="running", turn=None):
    if not _HEARTBEAT_ENABLED:
        return
    hb_path = os.environ.get("CIV6_HEARTBEAT_PATH", HEARTBEAT_JSON_PATH)
    if not hb_path:
        return
    try:
        payload = {
            "ts": int(time.time()),
            "iso": time.strftime("%Y-%m-%d %H:%M:%S"),
            "cmd": str(cmd_name),
            "state": str(state),
            "turn": turn,
            "pid": os.getpid(),
        }
        _atomic_write_json(hb_path, payload)
    except Exception:
        pass


def _count_four_arg_unit_request_ops(lua_code):
    """Detect UnitManager.RequestOperation(a, b, c, d) calls (4+ top-level args)."""
    needle = "UnitManager.RequestOperation("
    start = 0
    while True:
        idx = lua_code.find(needle, start)
        if idx < 0:
            return False
        i = idx + len(needle)
        depth_paren = 1
        depth_brace = 0
        top_commas = 0
        in_str = None
        while i < len(lua_code) and depth_paren > 0:
            ch = lua_code[i]
            if in_str:
                if ch == "\\" and i + 1 < len(lua_code):
                    i += 2
                    continue
                if ch == in_str:
                    in_str = None
            else:
                if ch in ('"', "'"):
                    in_str = ch
                elif ch == "(":
                    depth_paren += 1
                elif ch == ")":
                    depth_paren -= 1
                    if depth_paren == 0:
                        break
                elif ch == "{":
                    depth_brace += 1
                elif ch == "}" and depth_brace > 0:
                    depth_brace -= 1
                elif ch == "," and depth_paren == 1 and depth_brace == 0:
                    top_commas += 1
            i += 1
        if top_commas >= 3:
            return True
        start = idx + len(needle)


def _assert_no_crash_lua(lua_code):
    """Block known Civ 6 C++ segfault & silent-failure Lua patterns before sending to FireTuner."""
    if not lua_code:
        return
    if any(op in lua_code for op in ("APPOINT_GOVERNOR", "ASSIGN_GOVERNOR", "PROMOTE_GOVERNOR")):
        raise ValueError(
            "CRASH_SHIELD_BLOCKED: Never call raw APPOINT_GOVERNOR/ASSIGN_GOVERNOR/PROMOTE_GOVERNOR in Lua! "
            "Use `turn_helper.py governor appoint|assign|promote ...`."
        )
    if "UnitCommandTypes.ACTIVATE_GREAT_PERSON" in lua_code:
        raise ValueError(
            "CRASH_SHIELD_BLOCKED: UnitCommandTypes.ACTIVATE_GREAT_PERSON is nil! "
            "Use `turn_helper.py unitcmd <uid> activate_gp` (GameInfo.UnitCommands.UNITCOMMAND_ACTIVATE_GREAT_PERSON.Hash)."
        )
    if _count_four_arg_unit_request_ops(lua_code):
        raise ValueError(
            "CRASH_SHIELD_BLOCKED: UnitManager.RequestOperation takes ONLY 3 args (unit, op, params)! "
            "Use `turn_helper.py move|ranged|air ...`."
        )
    if ("GIVE_INFLUENCE_TOKEN" in lua_code or "LEVY_MILITARY" in lua_code) and "PARAM_PLAYER_ID" in lua_code:
        raise ValueError(
            "CRASH_SHIELD_BLOCKED: GIVE_INFLUENCE_TOKEN / LEVY_MILITARY require PARAM_PLAYER_ONE, NOT PARAM_PLAYER_ID! "
            "Use `turn_helper.py envoy|levy ...`."
        )
    index_only_checks = [
        ("PARAM_COMMEMORATION_TYPE", r"PARAM_COMMEMORATION_TYPE[^\n;]*\.Hash|CommemorationTypes\.[A-Za-z0-9_]+\.Hash"),
        ("RequestPolicyChanges", r"RequestPolicyChanges[\s\S]{0,220}?\.Hash|Policies\.[A-Za-z0-9_]+\.Hash"),
        ("RECRUIT_GREAT_PERSON", r"RECRUIT_GREAT_PERSON[\s\S]{0,220}?\.Hash"),
        ("REJECT_GREAT_PERSON", r"REJECT_GREAT_PERSON[\s\S]{0,220}?\.Hash"),
        ("PARAM_YIELD_TYPE", r"PARAM_YIELD_TYPE[^\n;]*\.Hash|Yields(?:\[[^\]]+\]|\.[A-Za-z0-9_]+)\.Hash"),
        ("UnitCommandTypes.PROMOTE", r"UnitCommandTypes\.PROMOTE[\s\S]{0,180}?\.Hash"),
        ("MOVE_GREAT_WORK_BUILDING", r"PARAM_BUILDING_(?:SRC|DEST)[^\n;]*\.Hash"),
        ("DealItem_SetValueType", r"SetValueType\s*\([^\n)]*\.Hash"),
    ]
    for label, pat in index_only_checks:
        if re.search(pat, lua_code):
            raise ValueError(
                f"CRASH_SHIELD_BLOCKED: {label} requires .Index, NOT .Hash! Use the corresponding turn_helper.py v3 CLI subcommand."
            )


def _lua_quote(s):
    return json.dumps(str(s))


def _clean_flags(argv, flags_with_val=None):
    flags_with_val = set(flags_with_val or ())
    pos = []
    opts = {}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a.startswith("--"):
            key = a[2:]
            if key in flags_with_val and i + 1 < len(argv):
                opts[key] = argv[i + 1]
                i += 2
                continue
            opts[key] = True
            i += 1
        else:
            pos.append(a)
            i += 1
    return pos, opts


def parse_snapshot_lines(lines):
    snap = {
        "schema_version": 5,
        "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "meta": {"game_speed": "GAMESPEED_STANDARD", "speed_mult": 100},
        "era": {},
        "techs": {"count": 0, "unlocked": []},
        "civics": {"count": 0, "policies": [], "policy_slots": [], "policy_unlock_cost": -1, "unlocked": []},
        "resources": {"strategic": {}, "luxury": {}},
        "governors": {"available_titles": 0, "total_titles": 0, "spent_titles": 0, "appointed": []},
        "cities": [],
        "captured_cities_pending": [],
        "trade_routes": [],
        "spy_status": {"active": 0, "cap": 0},
        "units": [],
        "air_bases": [],
        "pillaged_improvements": [],
        "owned_resources_unimproved": [],
        "mineable_hills": [],
        "monopolies": {"opportunities": [], "product_slots": []},
        "babylon_eurekas": [],
        "bomber_beeline": {},
        "empire_audit": [],
        "unit_alerts": {"lost_units": [], "critical_hp": [], "unmoved_units": []},
        "zombie_state": {"deaths": -1, "est_cs_vs_us": 20, "visible_count": 0, "nearest_dist": 99},
        "victory_race": [],
        "victory_alerts": {},
        "envoys_banked": 0,
        "majors": [],
        "active_deals": [],
        "city_states": [],
        "great_people": [],
        "visible_units": [],
        "visible_cities": [],
        "barbarian_camps": [],
        "barbarian_clans": [],
        "blockers": [],
        "can_end_turn": False,
        "pre_endturn_warnings": [],
        "lua_errors": [],
    }
    city_by_id = {}
    unit_by_id = {}
    major_by_id = {}

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if "LUA_ERR|" in line or "Runtime Error" in line or "Syntax Error" in line:
            snap["lua_errors"].append(line)
            continue
        parts = line.split("|")
        tag = parts[0]

        try:
            if tag == "SNAP_META" and len(parts) >= 22:
                prev_spd = snap["meta"].get("game_speed", "GAMESPEED_STANDARD")
                prev_mult = snap["meta"].get("speed_mult", 100)
                snap["meta"] = {
                    "turn": int(parts[1]),
                    "turn_active": parts[2] == "true",
                    "alive": parts[3] == "true",
                    "civ": parts[4],
                    "score": int(parts[5]),
                    "military_strength": int(parts[6]),
                    "gold": float(parts[7]),
                    "gpt": float(parts[8]),
                    "science_per_turn": float(parts[9]),
                    "culture_per_turn": float(parts[10]),
                    "faith": float(parts[11]),
                    "faith_per_turn": float(parts[12]),
                    "favor": int(parts[13]),
                    "favor_per_turn": int(parts[14]),
                    "trade_active": int(parts[15]),
                    "trade_cap": int(parts[16]),
                    "researching_tech": parts[17],
                    "researching_tech_turns": int(parts[18]),
                    "progressing_civic": parts[19],
                    "progressing_civic_turns": int(parts[20]),
                    "government": parts[21],
                    "pantheon": parts[22] if len(parts) >= 23 else "NONE",
                    "game_speed": prev_spd,
                    "speed_mult": prev_mult,
                }
            elif tag == "SNAP_SPEED" and len(parts) >= 3:
                snap["meta"]["game_speed"] = parts[1]
                snap["meta"]["speed_mult"] = int(parts[2])
            elif tag == "SNAP_ERA" and len(parts) >= 6:
                snap["era"] = {
                    "current_era": int(parts[1]),
                    "era_score": int(parts[2]),
                    "dark_threshold": int(parts[3]),
                    "golden_threshold": int(parts[4]),
                    "next_era_countdown": int(parts[5]),
                }
            elif tag == "SNAP_TECHS" and len(parts) >= 3:
                snap["techs"] = {
                    "count": int(parts[1]),
                    "unlocked": [x for x in parts[2].split(",") if x],
                }
            elif tag == "SNAP_POLICY_SLOT" and len(parts) >= 4:
                snap["civics"]["policy_slots"].append({
                    "slot": int(parts[1]),
                    "slot_type": parts[2],
                    "policy": parts[3],
                })
            elif tag == "SNAP_POLICY_UNLOCK" and len(parts) >= 2:
                snap["civics"]["policy_unlock_cost"] = int(parts[1])
            elif tag == "SNAP_CIVICS" and len(parts) >= 4:
                snap["civics"]["count"] = int(parts[1])
                snap["civics"]["policies"] = [x for x in parts[2].split(",") if x]
                snap["civics"]["unlocked"] = [x for x in parts[3].split(",") if x]
            elif tag == "SNAP_STRAT" and len(parts) >= 7:
                snap["resources"]["strategic"][parts[1]] = {
                    "amount": int(parts[2]),
                    "per_turn": int(parts[3]),
                    "cap": int(parts[4]),
                    "unit_demand": int(parts[5]),
                    "power_demand": int(parts[6]),
                }
            elif tag == "SNAP_LUX" and len(parts) >= 3:
                snap["resources"]["luxury"][parts[1]] = int(parts[2])
            elif tag == "SNAP_GOV_PTS" and len(parts) >= 4:
                snap["governors"]["available_titles"] = int(parts[1])
                snap["governors"]["total_titles"] = int(parts[2])
                snap["governors"]["spent_titles"] = int(parts[3])
            elif tag == "SNAP_GOV" and len(parts) >= 9:
                snap["governors"]["appointed"].append({
                    "type": parts[1],
                    "owner_id": int(parts[2]),
                    "city_id": int(parts[3]),
                    "city_name": parts[4],
                    "established": parts[5] == "true",
                    "turns_to_establish": int(parts[6]),
                    "neutralized_turns": int(parts[7]),
                    "promotions": [x for x in parts[8].split(",") if x],
                })
            elif tag == "SNAP_GOV" and len(parts) >= 5:
                snap["governors"]["appointed"].append({
                    "type": parts[1],
                    "owner_id": -1,
                    "city_id": int(parts[2]),
                    "city_name": "UNKNOWN",
                    "established": parts[3] == "true",
                    "turns_to_establish": 0,
                    "neutralized_turns": 0,
                    "promotions": [x for x in parts[4].split(",") if x],
                })
            elif tag == "SNAP_CITY" and len(parts) >= 23:
                cid = int(parts[1])
                walls_val = int(parts[10])
                max_walls_val = int(parts[11])
                cobj = {
                    "id": cid,
                    "name": parts[2],
                    "x": int(parts[3]),
                    "y": int(parts[4]),
                    "pop": int(parts[5]),
                    "housing": float(parts[6]),
                    "grow_turns": int(parts[7]),
                    "hp": int(parts[8]),
                    "max_hp": int(parts[9]),
                    "walls": walls_val,
                    "max_walls": max_walls_val,
                    "can_repair_walls": False,
                    "wall_repair_needed": False,
                    "defense": int(parts[12]),
                    "loyalty": float(parts[13]),
                    "loyalty_per_turn": float(parts[14]),
                    "turns_to_conversion": int(parts[15]),
                    "yields": {
                        "food": float(parts[16]),
                        "prod": float(parts[17]),
                        "gold": float(parts[18]),
                        "sci": float(parts[19]),
                        "cul": float(parts[20]),
                    },
                    "prod": parts[21],
                    "prod_turns": int(parts[22]),
                    "districts": [x for x in parts[23].split(",") if x] if len(parts) > 23 else [],
                    "pillaged_districts": [],
                    "pillaged_buildings": [],
                }
                snap["cities"].append(cobj)
                city_by_id[cid] = cobj
            elif tag == "SNAP_CITY_WALL_REPAIR" and len(parts) >= 3:
                cid = int(parts[1])
                if cid in city_by_id:
                    can_rep = (parts[2] == "true")
                    city_by_id[cid]["can_repair_walls"] = can_rep
                    city_by_id[cid]["wall_repair_needed"] = bool(
                        can_rep and city_by_id[cid]["max_walls"] > 0 and city_by_id[cid]["walls"] < city_by_id[cid]["max_walls"]
                    )
            elif tag == "SNAP_CITY_PILLAGED" and len(parts) >= 4:
                cid = int(parts[1])
                if cid in city_by_id:
                    city_by_id[cid]["pillaged_districts"] = [x for x in parts[2].split(",") if x]
                    city_by_id[cid]["pillaged_buildings"] = [x for x in parts[3].split(",") if x]
            elif tag == "SNAP_CAPTURED_PENDING" and len(parts) >= 5:
                snap["captured_cities_pending"].append({
                    "id": int(parts[1]),
                    "name": parts[2],
                    "x": int(parts[3]),
                    "y": int(parts[4]),
                })
            elif tag == "SNAP_ROUTE" and len(parts) >= 5:
                snap["trade_routes"].append({
                    "origin_city_id": int(parts[1]),
                    "dest_player_id": int(parts[2]),
                    "dest_city_id": int(parts[3]),
                    "dest_civ": parts[4],
                })
            elif tag == "SNAP_SPY_CAP" and len(parts) >= 3:
                snap["spy_status"] = {"active": int(parts[1]), "cap": int(parts[2])}
            elif tag == "SNAP_UNIT" and len(parts) >= 12:
                uid = int(parts[1])
                uobj = {
                    "id": uid,
                    "type": parts[2],
                    "x": int(parts[3]),
                    "y": int(parts[4]),
                    "moves": float(parts[5]),
                    "max_moves": float(parts[6]),
                    "hp": int(parts[7]),
                    "max_hp": int(parts[8]),
                    "charges": int(parts[9]),
                    "can_promote": parts[10] == "true",
                    "can_upgrade": parts[11] == "true",
                    "formation": parts[12] if len(parts) >= 13 else "STANDARD",
                    "spy_op": parts[13] if len(parts) >= 14 else "NONE",
                    "spy_turns_left": int(parts[14]) if len(parts) >= 15 else 0,
                    "trader_idle": (parts[15] == "true") if len(parts) >= 16 else False,
                    "fortify_turns": int(parts[16]) if len(parts) >= 17 else 0,
                    "upgrade_cost": 0,
                    "upgrade_target": "",
                }
                snap["units"].append(uobj)
                unit_by_id[uid] = uobj
            elif tag == "SNAP_UNIT_UPGRADE" and len(parts) >= 4:
                uid = int(parts[1])
                if uid in unit_by_id:
                    unit_by_id[uid]["upgrade_cost"] = int(parts[2])
                    unit_by_id[uid]["upgrade_target"] = parts[3]
            elif tag == "SNAP_UNIT_XP" and len(parts) >= 7:
                uid = int(parts[1])
                if uid in unit_by_id:
                    unit_by_id[uid]["level"] = int(parts[2])
                    unit_by_id[uid]["xp"] = int(parts[3])
                    unit_by_id[uid]["xp_next"] = int(parts[4])
                    unit_by_id[uid]["promotions"] = [p for p in parts[5].split(",") if p]
                    unit_by_id[uid]["available_promotions"] = [p for p in parts[6].split(",") if p]
            elif tag == "SNAP_ENVOY_BANK" and len(parts) >= 2:
                snap["envoys_banked"] = int(parts[1])
            elif tag == "SNAP_MAJOR" and len(parts) >= 11:
                pid = int(parts[1])
                mobj = {
                    "player_id": pid,
                    "civ": parts[2],
                    "at_war": parts[3] == "true",
                    "friend": parts[4] == "true",
                    "delegation": parts[5] == "true",
                    "military_strength": int(parts[6]),
                    "score": int(parts[7]),
                    "cities": int(parts[8]),
                    "gold": float(parts[9]),
                    "gpt": float(parts[10]),
                    "denounced_us": False,
                    "we_denounced": False,
                    "alliance": "NONE",
                    "peace_turns_remaining": 0,
                }
                snap["majors"].append(mobj)
                major_by_id[pid] = mobj
            elif tag == "SNAP_MAJOR_EXTRA" and len(parts) >= 6:
                pid = int(parts[1])
                if pid in major_by_id:
                    major_by_id[pid]["denounced_us"] = parts[2] == "true"
                    major_by_id[pid]["we_denounced"] = parts[3] == "true"
                    major_by_id[pid]["alliance"] = parts[4]
                    major_by_id[pid]["peace_turns_remaining"] = int(parts[5])
            elif tag == "SNAP_ACTIVE_DEAL" and len(parts) >= 4:
                snap["active_deals"].append({
                    "other_player_id": int(parts[1]),
                    "other_civ": parts[2],
                    "items": parts[3],
                })
            elif tag == "SNAP_CS" and len(parts) >= 6:
                snap["city_states"].append({
                    "player_id": int(parts[1]),
                    "civ": parts[2],
                    "our_envoys": int(parts[3]),
                    "suzerain_id": int(parts[4]),
                    "max_other_envoys": int(parts[5]),
                })
            elif tag == "SNAP_GP" and len(parts) >= 11:
                snap["great_people"].append({
                    "class": parts[1],
                    "individual": parts[2],
                    "era": parts[3],
                    "cost": int(parts[4]),
                    "our_points": float(parts[5]),
                    "our_per_turn": float(parts[6]),
                    "can_recruit": parts[7] == "true",
                    "top_rival": parts[8],
                    "top_rival_points": float(parts[9]),
                    "top_rival_per_turn": float(parts[10]),
                })
            elif tag == "SNAP_VIS_UNIT" and len(parts) >= 9:
                snap["visible_units"].append({
                    "player_id": int(parts[1]),
                    "owner_tag": parts[2],
                    "type": parts[3],
                    "x": int(parts[4]),
                    "y": int(parts[5]),
                    "hp": int(parts[6]),
                    "max_hp": int(parts[7]),
                    "dist_to_city": int(parts[8]),
                })
            elif tag == "SNAP_VIS_CITY" and len(parts) >= 14:
                snap["visible_cities"].append({
                    "player_id": int(parts[1]),
                    "civ": parts[2],
                    "name": parts[3],
                    "x": int(parts[4]),
                    "y": int(parts[5]),
                    "pop": int(parts[6]),
                    "defense": int(parts[7]),
                    "hp": int(parts[8]),
                    "max_hp": int(parts[9]),
                    "walls": int(parts[10]),
                    "max_walls": int(parts[11]),
                    "visible_now": parts[12] == "true",
                    "dist_to_city": int(parts[13]),
                })
            elif tag == "SNAP_BARB_CAMP" and len(parts) >= 5:
                snap["barbarian_camps"].append({
                    "x": int(parts[1]),
                    "y": int(parts[2]),
                    "dist_to_city": int(parts[3]),
                    "visible_now": parts[4] == "true",
                })
            elif tag == "SNAP_CLAN" and len(parts) >= 18:
                snap["barbarian_clans"].append({
                    "tribe_idx": int(parts[1]),
                    "x": int(parts[2]),
                    "y": int(parts[3]),
                    "name": parts[4],
                    "tribe_type": parts[5],
                    "dist_to_city": int(parts[6]),
                    "conv_pts": int(parts[7]),
                    "conv_req": int(parts[8]),
                    "conv_pct": int(parts[9]),
                    "bribe_turns_left": int(parts[10]),
                    "incite_src": int(parts[11]),
                    "incite_tgt": int(parts[12]),
                    "can_hire": parts[13] == "true",
                    "can_bribe": parts[14] == "true",
                    "can_ransom": parts[15] == "true",
                    "can_incite": parts[16] == "true",
                    "hire_desc": parts[17],
                })
            elif tag == "SNAP_AIR_BASE" and len(parts) >= 8:
                snap["air_bases"].append({
                    "type": parts[1],
                    "x": int(parts[2]),
                    "y": int(parts[3]),
                    "owner_id": int(parts[4]),
                    "pillaged": parts[5] == "true",
                    "used": int(parts[6]),
                    "cap": int(parts[7]),
                })
            elif tag == "SNAP_PILLAGED_IMP" and len(parts) >= 8:
                snap["pillaged_improvements"].append({
                    "x": int(parts[1]),
                    "y": int(parts[2]),
                    "owner_id": int(parts[3]),
                    "city_id": int(parts[4]),
                    "improvement_type": parts[5],
                    "resource_type": parts[6],
                    "route_pillaged": parts[7] == "true",
                })
            elif tag == "SNAP_UNIMPROVED_RES" and len(parts) >= 6:
                snap["owned_resources_unimproved"].append({
                    "x": int(parts[1]),
                    "y": int(parts[2]),
                    "city_id": int(parts[3]),
                    "resource_type": parts[4],
                    "class": parts[5],
                })
            elif tag == "SNAP_MINEABLE_HILL" and len(parts) >= 6:
                snap["mineable_hills"].append({
                    "x": int(parts[1]),
                    "y": int(parts[2]),
                    "city_id": int(parts[3]),
                    "owned": parts[4] == "true",
                    "buy_cost": int(parts[5]),
                })
            elif tag == "SNAP_PRODUCT_SLOTS" and len(parts) >= 5:
                snap["monopolies"]["product_slots"].append({
                    "city_id": int(parts[1]),
                    "building": parts[2],
                    "used": int(parts[3]),
                    "total": int(parts[4]),
                })
            elif tag == "SNAP_MONO_OPP" and len(parts) >= 10:
                snap["monopolies"]["opportunities"].append({
                    "kind": parts[1],
                    "resource": parts[2],
                    "controlled": int(parts[3]),
                    "map_total": int(parts[4]),
                    "city_id": int(parts[5]),
                    "x": int(parts[6]),
                    "y": int(parts[7]),
                    "holder_pid": int(parts[8]),
                    "holder_civ": parts[9],
                })
            elif tag == "SNAP_EUREKA" and len(parts) >= 7:
                snap["babylon_eurekas"].append({
                    "tech": parts[1],
                    "boosted": parts[2] == "true",
                    "can_boost": parts[3] == "true",
                    "have": int(parts[4]),
                    "need": int(parts[5]),
                    "hint": parts[6],
                })
            elif tag == "SNAP_ZOMBIE" and len(parts) >= 5:
                snap["zombie_state"] = {
                    "deaths": int(parts[1]),
                    "est_cs_vs_us": int(parts[2]),
                    "visible_count": int(parts[3]),
                    "nearest_dist": int(parts[4]),
                }
            elif tag == "SNAP_VICTORY" and len(parts) >= 16:
                snap["victory_race"].append({
                    "player_id": int(parts[1]),
                    "civ": parts[2],
                    "cities": int(parts[3]),
                    "techs": int(parts[4]),
                    "sci_pt": float(parts[5]),
                    "cul_pt": float(parts[6]),
                    "staycationers": int(parts[7]),
                    "tourists": int(parts[8]),
                    "ly": int(parts[9]),
                    "ly_needed": int(parts[10]),
                    "ly_pt": int(parts[11]),
                    "dvp": int(parts[12]),
                    "space_stage": int(parts[13]),
                    "spaceports": int(parts[14]),
                    "spaceport_coords": [x for x in parts[15].split(";") if x],
                })
            elif tag == "SNAP_BLOCKER" and len(parts) >= 3:
                snap["blockers"].append({"type": parts[1], "message": parts[2]})
            elif tag == "SNAP_CAN_END" and len(parts) >= 2:
                snap["can_end_turn"] = parts[1] == "true"
        except Exception as exc:
            snap["lua_errors"].append(f"PARSE_ERR|{tag}|{exc}|{line}")

    # Compute top-level Victory Alerts (true Civ 6 Culture threshold: rival_tourists / max_other_stay)
    vr = snap["victory_race"]
    if vr:
        ours = next((v for v in vr if v["player_id"] == 0), None)
        our_stay = ours["staycationers"] if ours else 0
        rivals = [v for v in vr if v["player_id"] != 0]
        top_cul = None
        top_cul_ratio = -1.0
        for r in rivals:
            other_stays = [v["staycationers"] for v in vr if v["player_id"] != r["player_id"]]
            max_other_stay = max(other_stays) if other_stays else 1
            ratio = r["tourists"] / max(1, max_other_stay)
            if ratio > top_cul_ratio or (ratio == top_cul_ratio and top_cul and r["tourists"] > top_cul["tourists"]):
                top_cul_ratio = ratio
                top_cul = {
                    "player_id": r["player_id"],
                    "civ": r["civ"],
                    "tourists": r["tourists"],
                    "max_other_stay": max_other_stay,
                    "culture_ratio": round(ratio, 3),
                    "gap_to_win": max_other_stay + 1 - r["tourists"],
                }
        if top_cul and top_cul["tourists"] <= 0:
            top_cul = None
        top_sci = None
        if rivals:
            s_best = max(rivals, key=lambda x: (x["ly"], x["space_stage"], x["spaceports"], x["techs"], x["sci_pt"]))
            if s_best["ly"] > 0 or s_best["space_stage"] > 0 or s_best["spaceports"] > 0:
                eta = int((s_best["ly_needed"] - s_best["ly"] + max(1, s_best["ly_pt"]) - 1) // max(1, s_best["ly_pt"])) if s_best["ly"] > 0 or s_best["ly_pt"] > 0 else -1
                top_sci = {
                    "player_id": s_best["player_id"],
                    "civ": s_best["civ"],
                    "ly": s_best["ly"],
                    "ly_needed": s_best["ly_needed"],
                    "ly_pt": s_best["ly_pt"],
                    "eta_turns": eta,
                    "space_stage": s_best["space_stage"],
                    "spaceports": s_best["spaceports"],
                    "spaceport_coords": s_best["spaceport_coords"],
                }
        top_dip = None
        if rivals:
            d_best = max(rivals, key=lambda x: x["dvp"])
            if d_best["dvp"] > 0:
                top_dip = {"player_id": d_best["player_id"], "civ": d_best["civ"], "dvp": d_best["dvp"]}
        snap["victory_alerts"] = {
            "our_staycationers": our_stay,
            "top_culture_rival": top_cul,
            "top_science_rival": top_sci,
            "top_diplo_rival": top_dip,
        }

    return snap


def print_snapshot_summary(snap, out_path=SNAPSHOT_JSON_PATH):
    m = snap.get("meta", {})
    e = snap.get("era", {})
    print(
        f"SNAP|T={m.get('turn', -1)}|ACT={m.get('turn_active')}|Score={m.get('score', 0)}|MIL={m.get('military_strength', 0)}"
        f"|Gold={m.get('gold', 0):.1f}({m.get('gpt', 0):+.1f})|Sci={m.get('science_per_turn', 0):.1f}|Cul={m.get('culture_per_turn', 0):.1f}"
        f"|Faith={m.get('faith', 0):.0f}({m.get('faith_per_turn', 0):+.1f})|Favor={m.get('favor', 0)}({m.get('favor_per_turn', 0):+d})"
        f"|Trade={m.get('trade_active', 0)}/{m.get('trade_cap', 0)}|Spy={snap.get('spy_status', {}).get('active', 0)}/{snap.get('spy_status', {}).get('cap', 0)}"
        f"|Era={e.get('current_era', -1)}({e.get('era_score', 0)}/{e.get('golden_threshold', 0)},cd={e.get('next_era_countdown', -1)})"
        f"|Tech={m.get('researching_tech')}({m.get('researching_tech_turns')}t)|Civic={m.get('progressing_civic')}({m.get('progressing_civic_turns')}t)"
        f"|Gov={m.get('government')}|Pantheon={m.get('pantheon', 'NONE')}"
    )
    strat = snap["resources"]["strategic"]
    if strat:
        s_str = ",".join(
            f"{k.replace('RESOURCE_', '')}={v['amount']}/{v['cap']}({v['per_turn']:+d})"
            for k, v in strat.items()
        )
        print(f"STRAT|{s_str}")
    lux = snap["resources"]["luxury"]
    if lux:
        l_str = ",".join(f"{k.replace('RESOURCE_', '')}={v}" for k, v in lux.items())
        print(f"LUX|{l_str}")
    g = snap["governors"]
    gov_list = ",".join(
        f"{a['type'].replace('GOVERNOR_','')}:P{a['owner_id']}:{a['city_id']}({a['city_name']})"
        + ("" if a["established"] else f"[{a['turns_to_establish']}t]")
        for a in g.get("appointed", [])
    )
    print(
        f"GOV|avail={g['available_titles']}/{g['total_titles']}|envBank={snap['envoys_banked']}"
        f"|techs={snap['techs']['count']}|civics={snap['civics']['count']}|polUnlock={snap['civics'].get('policy_unlock_cost', -1)}"
        + (f"|{gov_list}" if gov_list else "")
    )
    if snap["civics"].get("policy_slots"):
        ps_str = ",".join(
            f"{s['slot']}:{s['slot_type'].replace('SLOT_','')[:3]}={s['policy'].replace('POLICY_','')}"
            for s in snap["civics"]["policy_slots"]
        )
        print(f"POL_SLOTS|{ps_str}")
    for c in snap["cities"]:
        pill = ""
        if c.get("pillaged_districts") or c.get("pillaged_buildings"):
            pill = f"|PILLAGED={','.join(c['pillaged_districts'] + c['pillaged_buildings'])}"
        if c.get("wall_repair_needed"):
            pill += "|WALL_REPAIR_NEEDED"
        print(
            f"CITY|id={c['id']}|{c['name']}|({c['x']},{c['y']})|pop={c['pop']}|P={c['yields']['prod']:.1f}|hp={c['hp']}/{c['max_hp']}"
            f"|walls={c['walls']}/{c['max_walls']}|def={c['defense']}|loy={c['loyalty']:.0f}({c['loyalty_per_turn']:+.1f})"
            f"|prod={c['prod']}({c['prod_turns']}t){pill}"
        )
    for pi in snap.get("pillaged_improvements", []):
        print(
            f"PILLAGED_IMP|({pi['x']},{pi['y']})|own=P{pi['owner_id']}|cid={pi['city_id']}"
            f"|imp={pi['improvement_type']}|res={pi['resource_type']}|routePil={pi['route_pillaged']}"
        )
    for ur in snap.get("owned_resources_unimproved", []):
        print(f"UNIMPROVED_RES|({ur['x']},{ur['y']})|cid={ur['city_id']}|{ur['resource_type']}|{ur['class']}")
    if snap.get("mineable_hills"):
        mh = ",".join(
            f"({h['x']},{h['y']})" + ("" if h["owned"] else f"[{h['buy_cost']}G]")
            for h in snap["mineable_hills"][:8]
        )
        print(f"MINEABLE_HILLS|{mh}")
    for mo in snap.get("monopolies", {}).get("opportunities", []):
        if mo["kind"] != "MONOPOLY_WATCH":
            print(f"MONO_OPP|{mo['kind']}|{mo['resource']}|{mo['controlled']}/{mo['map_total']}|cid={mo['city_id']}|({mo['x']},{mo['y']})")
        else:
            print(f"MONOPOLY|{mo['resource']}|P{mo['holder_pid']}:{mo['holder_civ']}|{mo['controlled']}/{mo['map_total']}")
    near_eu = [eu for eu in snap.get("babylon_eurekas", []) if (eu["have"] > 0 or eu["tech"] in ("TECH_APPRENTICESHIP", "TECH_MACHINERY", "TECH_METAL_CASTING", "TECH_STEEL", "TECH_RADIO"))]
    if near_eu:
        eu_s = ",".join(f"{x['tech'].replace('TECH_','')}:{x['have']}/{x['need']}({x['hint']})" for x in near_eu[:8])
        print(f"EUREKAS|{eu_s}")
    va = snap.get("victory_alerts", {})
    if va:
        tc = va.get("top_culture_rival")
        ts = va.get("top_science_rival")
        td = va.get("top_diplo_rival")
        c_str = f"{tc['civ']}={tc['tourists']}/{tc['max_other_stay']}({int(tc['culture_ratio']*100)}%)" if tc else "NONE"
        s_str = f"{ts['civ']}=LY:{ts['ly']}/{ts['ly_needed']}(+{ts['ly_pt']}/t,SP={ts['spaceports']})" if ts else "NONE"
        d_str = f"{td['civ']}={td['dvp']}/20" if td else "NONE"
        z = snap.get("zombie_state", {})
        print(f"VICTORY|ourStay={va.get('our_staycationers', 0)}|TopCul={c_str}|TopSci={s_str}|TopDip={d_str}|Zombies=deaths:{z.get('deaths', -1)},cs~{z.get('est_cs_vs_us', 20)},vis:{z.get('visible_count', 0)}")
    for cp in snap.get("captured_cities_pending", []):
        print(f"CAPTURED_PENDING|id={cp['id']}|{cp['name']}|({cp['x']},{cp['y']})")
    for rt in snap.get("trade_routes", []):
        print(f"ROUTE|orig={rt['origin_city_id']}|dest=P{rt['dest_player_id']}:{rt['dest_civ']}({rt['dest_city_id']})")
    for u in snap["units"]:
        flags = ""
        if u.get("formation", "STANDARD") != "STANDARD":
            flags += f"|{u['formation']}"
        if u.get("spy_op", "NONE") != "NONE":
            flags += f"|SPY:{u['spy_op'].replace('UNITOPERATION_SPY_', '')}({u.get('spy_turns_left', 0)}t)"
        if u.get("trader_idle"):
            flags += "|IDLE_TRADER"
        if u["can_promote"]:
            flags += "|PROMO"
        if u["can_upgrade"]:
            flags += f"|UP:{u.get('upgrade_target', '')}({u.get('upgrade_cost', 0)}G)"
        elif u.get("upgrade_target"):
            flags += f"|UP_LOCKED:{u['upgrade_target']}({u.get('upgrade_cost', 0)}G)"
        print(
            f"UNIT|id={u['id']}|{u['type']}|({u['x']},{u['y']})|mv={u['moves']:.1f}/{u['max_moves']:.1f}"
            f"|hp={u['hp']}/{u['max_hp']}|chg={u['charges']}{flags}"
        )
    for mj in snap["majors"]:
        extra = ""
        if mj.get("peace_turns_remaining", 0) > 0:
            extra += f"|peace={mj['peace_turns_remaining']}t"
        if mj.get("denounced_us"):
            extra += "|DENOUNCED_US"
        print(
            f"MAJOR|P{mj['player_id']}|{mj['civ']}|war={mj['at_war']}|friend={mj['friend']}|del={mj['delegation']}"
            f"|mil={mj['military_strength']}|cities={mj['cities']}|Gold={mj['gold']:.0f}({mj['gpt']:+.0f}){extra}"
        )
    for ad in snap.get("active_deals", []):
        print(f"ACTIVE_DEAL|P{ad['other_player_id']}:{ad['other_civ']}|{ad['items']}")
    for gp in snap["great_people"]:
        print(
            f"GP|{gp['class']}|{gp['individual']}({gp['era']})|cost={gp['cost']}"
            f"|ours={gp['our_points']:.0f}(+{gp['our_per_turn']:.1f})|rival={gp['top_rival']}:{gp['top_rival_points']:.0f}(+{gp['top_rival_per_turn']:.1f})|rec={gp['can_recruit']}"
        )
    for vu in snap["visible_units"]:
        print(f"VIS_UNIT|{vu['owner_tag']}|{vu['type']}|({vu['x']},{vu['y']})|hp={vu['hp']}/{vu['max_hp']}|dCity={vu['dist_to_city']}")
    for vc in snap["visible_cities"]:
        print(
            f"VIS_CITY|P{vc['player_id']}:{vc['civ']}|{vc['name']}|({vc['x']},{vc['y']})|pop={vc['pop']}"
            f"|def={vc['defense']}|hp={vc['hp']}|walls={vc['walls']}/{vc['max_walls']}|vis={vc['visible_now']}"
        )
    for cl in snap.get("barbarian_clans", []):
        print(
            f"CLAN|idx={cl['tribe_idx']}|{cl['name']}|({cl['x']},{cl['y']})|dCity={cl['dist_to_city']}"
            f"|conv={cl['conv_pct']}%|hire={cl['can_hire']}|bribe={cl['can_bribe']}|incite={cl['can_incite']}"
            + (f"|{cl['hire_desc']}" if cl.get("hire_desc") else "")
        )
    if not snap.get("barbarian_clans"):
        for bc in snap["barbarian_camps"]:
            print(f"BARB_CAMP|({bc['x']},{bc['y']})|dCity={bc['dist_to_city']}|vis={bc['visible_now']}")
    for b in snap["blockers"]:
        print(f"BLOCKER|{b['type']}|{b['message']}")
    print(f"CAN_END={snap['can_end_turn']}|SCHEMA=5|SNAPSHOT_JSON={out_path}")
    for err in snap["lua_errors"]:
        print(f"SNAPSHOT_ERR|{err}")


def _load_turn_skips(run_dir, turn):
    p = os.path.join(run_dir, "turn_skips.json")
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("turn") != turn:
            return {}
        return data.get("skips", {})
    except Exception:
        return {}


def _save_turn_skips(run_dir, turn, skips):
    p = os.path.join(run_dir, "turn_skips.json")
    _atomic_write_json(p, {"turn": turn, "skips": skips})


def skip_unit_cmd(c, uid, reason, snap_path=None):
    reason_up = str(reason or "").upper().strip()
    if reason_up not in VALID_SKIP_REASONS:
        raise ValueError(f"Invalid skip reason '{reason}'. Valid: {sorted(VALID_SKIP_REASONS)}")
    raw_turn = _get_current_turn_fast(c)
    if isinstance(raw_turn, (tuple, list)):
        turn = raw_turn[0] if len(raw_turn) > 0 else None
    else:
        turn = raw_turn
    if turn is None:
        snap = export_snapshot(c, quiet=True)
        turn = snap.get("meta", {}).get("turn", 0)
    turn = int(turn)
    run_dir = _run_dir_for(snap_path)
    skips = _load_turn_skips(run_dir, turn)
    uid_str = str(int(uid))
    skips[uid_str] = reason_up
    _save_turn_skips(run_dir, turn, skips)
    print(f"OK:SKIP_UNIT|turn={turn}|uid={uid_str}|reason={reason_up}")


def compute_unmoved_units(snap, skips_map=None):
    """Return (unmoved_crit_list, partial_warn_list) enforcing EVERY unit acts every turn."""
    skips_map = skips_map or {}
    unmoved = []
    partial = []
    for u in snap.get("units", []):
        uid_s = str(u.get("id"))
        ut = u.get("type", "")
        mv = float(u.get("moves", 0.0))
        max_mv = float(u.get("max_moves", 2.0))
        hp = int(u.get("hp", 100))
        max_hp = int(u.get("max_hp", 100))
        fort = int(u.get("fortify_turns", 0))
        if mv <= 0.01:
            continue
        # Active trader already on route
        if ut == "UNIT_TRADER" and not u.get("trader_idle", False):
            continue
        # Active spy executing mission
        if ut == "UNIT_SPY" and u.get("spy_op", "NONE") not in ("NONE", ""):
            continue
        # Actively healing wounded unit
        if hp < max_hp and fort >= 1:
            continue
        # Explicitly justified for this exact turn
        if uid_s in skips_map:
            continue
        if max_mv > 0 and mv >= max_mv - 0.01:
            unmoved.append({
                "id": u["id"],
                "type": ut,
                "x": u["x"],
                "y": u["y"],
                "moves": mv,
                "max_moves": max_mv,
                "hp": hp,
                "charges": u.get("charges", 0),
                "fortify_turns": fort,
            })
        elif mv >= 1.0:
            partial.append({
                "id": u["id"],
                "type": ut,
                "x": u["x"],
                "y": u["y"],
                "moves": mv,
                "max_moves": max_mv,
                "hp": hp,
                "charges": u.get("charges", 0),
            })
    return unmoved, partial


def check_unit_deltas(snap, run_dir, update_prev=True):
    """Detect silent unit deaths across turns and critical HP (<45) on combat units."""
    prev_path = os.path.join(run_dir, "prev_units.json")
    cur_turn = snap.get("meta", {}).get("turn", 0)
    curr_units = {str(u["id"]): u for u in snap.get("units", [])}
    curr_positions = {(u["x"], u["y"]): u for u in snap.get("units", [])}
    lost_units = []

    try:
        with open(prev_path, "r", encoding="utf-8") as f:
            prev_data = json.load(f)
    except Exception:
        prev_data = None

    if prev_data and cur_turn >= prev_data.get("turn", 0):
        prev_units = prev_data.get("units", {})
        # Ignore expected single-use/expended civilian units
        expended_types = {
            "UNIT_SETTLER", "UNIT_NATURALIST", "UNIT_ARCHAEOLOGIST",
            "UNIT_TRADER", "UNIT_MISSIONARY", "UNIT_APOSTLE", "UNIT_GURU", "UNIT_INQUISITOR", "UNIT_ROCK_BAND",
        }
        for pid, pu in prev_units.items():
            if pid in curr_units:
                continue
            pt = pu.get("type", "")
            if pt in expended_types or pt.startswith("UNIT_GREAT_"):
                continue
            if pt in ("UNIT_BUILDER", "UNIT_MILITARY_ENGINEER") and int(pu.get("charges", 0)) <= 1:
                continue
            # Check if upgraded or merged into Corps/Army on same or adjacent hex
            px, py = pu.get("x", -1), pu.get("y", -1)
            merged_or_upgraded = False
            for cu in curr_units.values():
                if str(cu["id"]) not in prev_units and abs(cu["x"] - px) <= 1 and abs(cu["y"] - py) <= 1:
                    merged_or_upgraded = True
                    break
                if cu.get("formation") in ("CORPS", "ARMY") and abs(cu["x"] - px) <= 1 and abs(cu["y"] - py) <= 1:
                    merged_or_upgraded = True
                    break
            if not merged_or_upgraded:
                lost_units.append({
                    "id": int(pid),
                    "type": pt,
                    "last_x": px,
                    "last_y": py,
                    "prev_hp": pu.get("hp", 100),
                    "prev_turn": prev_data.get("turn", 0),
                })

    # Critical HP (<45) on non-civilian units
    non_combat = {
        "UNIT_SETTLER", "UNIT_BUILDER", "UNIT_TRADER", "UNIT_SPY", "UNIT_NATURALIST",
        "UNIT_ARCHAEOLOGIST", "UNIT_MILITARY_ENGINEER", "UNIT_BATTERING_RAM", "UNIT_SIEGE_TOWER",
        "UNIT_OBSERVATION_BALLOON", "UNIT_DRONE", "UNIT_MEDIC", "UNIT_SUPPLY_CONVOY",
    }
    critical_hp = []
    for u in snap.get("units", []):
        ut = u.get("type", "")
        if ut in non_combat or ut.startswith("UNIT_GREAT_"):
            continue
        if int(u.get("hp", 100)) < 45:
            critical_hp.append({
                "id": u["id"],
                "type": ut,
                "hp": u["hp"],
                "x": u["x"],
                "y": u["y"],
            })

    if update_prev:
        compact = {
            str(u["id"]): {
                "type": u["type"], "x": u["x"], "y": u["y"],
                "hp": u["hp"], "charges": u.get("charges", 0), "formation": u.get("formation", "STANDARD"),
            }
            for u in snap.get("units", [])
        }
        _atomic_write_json(prev_path, {"turn": cur_turn, "units": compact})

    return lost_units, critical_hp


def compute_bomber_and_audit(snap):
    """Compute Babylon Fast-Bomber Beeline milestones & Marathon/Standard empire audit alerts."""
    unlocked_t = set(snap.get("techs", {}).get("unlocked", []))
    unlocked_c = set(snap.get("civics", {}).get("unlocked", []))
    m = snap.get("meta", {})
    turn = int(m.get("turn", 1))
    mult = max(1, int(m.get("speed_mult", 100))) / 100.0  # 3.0 for Marathon, 1.0 for Standard
    cities = snap.get("cities", [])
    units = snap.get("units", [])
    strat = snap.get("resources", {}).get("strategic", {})

    stages = [
        ("S1_MINING", "TECH_MINING" in unlocked_t, "Research TECH_MINING first"),
        ("S2_BRONZE_IRON", "TECH_BRONZE_WORKING" in unlocked_t and "TECH_IRON_WORKING" in unlocked_t, "Kill 3 Barbs -> Bronze Working -> 1 Iron Mine -> Iron Working"),
        ("S3_APPRENTICESHIP", "TECH_APPRENTICESHIP" in unlocked_t, "Build 3 Mines -> Apprenticeship (IZ + 45-CS Men-at-Arms)"),
        ("S4_INDUSTRIALIZATION", "TECH_INDUSTRIALIZATION" in unlocked_t, "Build 2 IZs + 2 Workshops (1st FREE!) -> Industrialization (Coal/Factory/Ruhr)"),
        ("S5_STEAM_POWER", "TECH_STEAM_POWER" in unlocked_t, "1 Lumber Mill (Mass Prod) -> 2 Harbors + 2 Shipyards -> Steam Power"),
        ("S6_REFINING_OIL", "TECH_REFINING" in unlocked_t, "Build/Buy 1 Factory + 1 Coal Power Plant -> Refining (OIL for Biplanes!)"),
        ("S7_FLIGHT_BIPLANE", "TECH_FLIGHT" in unlocked_t, "Finish Ruhr Valley or Panama Canal -> Flight (Aerodrome + Biplanes + Balloon!)"),
        ("S8_ADV_FLIGHT_BOMBER", "TECH_ADVANCED_FLIGHT" in unlocked_t, "Build/Buy 2x UNIT_BIPLANE (needs Aerodrome + Oil) -> Advanced Flight (UNIT_BOMBER!)"),
        ("S9_RADIO_ALUMINUM", "TECH_RADIO" in unlocked_t, "CIVIC_CONSERVATION + 1,800 Marathon Faith Naturalist -> National Park -> Radio (ALUMINUM!)"),
    ]
    next_stage = next((f"{k}: {desc}" for k, done, desc in stages if not done), "ALL_BOMBER_TECHS_UNLOCKED — MASS PRODUCE BOMBERS & WIN!")

    # Count key districts & units
    all_dists = [d for c in cities for d in c.get("districts", [])]
    n_iz = sum(1 for d in all_dists if d == "DISTRICT_INDUSTRIAL_ZONE")
    n_harbor = sum(1 for d in all_dists if d == "DISTRICT_HARBOR")
    n_campus = sum(1 for d in all_dists if d == "DISTRICT_CAMPUS")
    n_ch = sum(1 for d in all_dists if d == "DISTRICT_COMMERCIAL_HUB")
    n_theater = sum(1 for d in all_dists if d == "DISTRICT_THEATER")
    n_holy = sum(1 for d in all_dists if d == "DISTRICT_HOLY_SITE")
    n_aero = sum(1 for d in all_dists if d == "DISTRICT_AERODROME")
    n_biplanes = sum(1 for u in units if u.get("type") == "UNIT_BIPLANE")
    n_bombers = sum(1 for u in units if u.get("type") in ("UNIT_BOMBER", "UNIT_JET_BOMBER"))
    n_xbows = sum(1 for u in units if u.get("type") == "UNIT_CROSSBOWMAN")

    nat_faith_cost = int(round(600 * mult))
    bomber_state = {
        "speed": m.get("game_speed", "GAMESPEED_STANDARD"),
        "speed_mult": mult,
        "next_milestone": next_stage,
        "stages": {k: done for k, done, _ in stages},
        "districts": {
            "IZ": n_iz, "Harbor": n_harbor, "Campus": n_campus,
            "CommercialHub": n_ch, "Theater": n_theater, "HolySite": n_holy, "Aerodrome": n_aero,
        },
        "air_force": {"biplanes": n_biplanes, "bombers": n_bombers},
        "resources_ready": {
            "oil_amt": strat.get("RESOURCE_OIL", {}).get("amount", 0),
            "oil_pt": strat.get("RESOURCE_OIL", {}).get("per_turn", 0),
            "aluminum_amt": strat.get("RESOURCE_ALUMINUM", {}).get("amount", 0),
            "aluminum_pt": strat.get("RESOURCE_ALUMINUM", {}).get("per_turn", 0),
        },
        "conservation_ready": "CIVIC_CONSERVATION" in unlocked_c,
        "faith_for_naturalist": f"{int(m.get('faith', 0))}/{nat_faith_cost} (+{m.get('faith_per_turn', 0):.1f}/t)",
    }

    audit = []
    # Blank Pop >= 5 cities with 0 specialty districts
    for c in cities:
        spec = [d for d in c.get("districts", []) if d != "DISTRICT_CITY_CENTER"]
        if c.get("pop", 0) >= 5 and len(spec) == 0:
            audit.append(f"BLANK_CITY|cid={c['id']}|{c['name']}|pop={c['pop']}|0_specialty_districts")
    # Midgame district minimums (scaled by speed_mult)
    if turn >= int(70 * mult) and n_campus == 0:
        audit.append(f"ZERO_CAMPUS|turn={turn}|build_at_least_2_campuses")
    if turn >= int(75 * mult) and n_ch == 0:
        audit.append(f"ZERO_COMMERCIAL_HUB|turn={turn}|build_2_CH_and_Banks_for_Economics_Corporations")
    if turn >= int(85 * mult) and n_iz < 2 and "TECH_APPRENTICESHIP" in unlocked_t and "TECH_INDUSTRIALIZATION" not in unlocked_t:
        audit.append(f"BOMBER_GATE_IZ|have={n_iz}/2|need_2_IZ_Workshops_for_Industrialization")
    if "TECH_INDUSTRIALIZATION" in unlocked_t and n_xbows > 4:
        audit.append(f"OBSOLETE_XBOW_SPAM|count={n_xbows}|stop_building_crossbowmen")
    if turn >= int(60 * mult) and len(cities) < 4:
        audit.append(f"LOW_CITY_COUNT|cities={len(cities)}|target>=4_by_T{int(60*mult)}")
    if turn >= int(110 * mult) and len(cities) < 8:
        audit.append(f"LOW_CITY_COUNT|cities={len(cities)}|target>=8_by_T{int(110*mult)}")
    if "TECH_FLIGHT" in unlocked_t and n_aero == 0:
        audit.append("BOMBER_GATE_AERODROME|0_aerodromes|place_DISTRICT_AERODROME_immediately")
    return bomber_state, audit


def write_role_slices(snap, run_dir):
    """Write 3 ultra-compact current-state-only JSON slices for specialized sub-agents."""
    m = snap.get("meta", {})
    at_war_with = [
        {"pid": mj["player_id"], "civ": mj["civ"], "mil": mj["military_strength"], "cities": mj["cities"]}
        for mj in snap.get("majors", []) if mj.get("at_war")
    ]
    tactics = {
        "schema": 5,
        "role": "tactics",
        "turn": m.get("turn"),
        "game_speed": m.get("game_speed"),
        "military_strength": m.get("military_strength"),
        "gold": m.get("gold"),
        "at_war_with": at_war_with,
        "unit_alerts": snap.get("unit_alerts", {}),
        "units": snap.get("units", []),
        "air_bases": snap.get("air_bases", []),
        "our_cities_defense": [
            {
                "id": c["id"], "name": c["name"], "x": c["x"], "y": c["y"],
                "hp": c["hp"], "max_hp": c["max_hp"], "walls": c["walls"], "max_walls": c["max_walls"],
                "defense": c["defense"], "loyalty": c["loyalty"], "loyalty_per_turn": c["loyalty_per_turn"],
            }
            for c in snap.get("cities", [])
        ],
        "captured_cities_pending": snap.get("captured_cities_pending", []),
        "visible_units": snap.get("visible_units", []),
        "visible_cities": snap.get("visible_cities", []),
        "barbarian_camps": snap.get("barbarian_camps", []),
        "zombie_state": snap.get("zombie_state", {}),
        "strategic_resources": snap.get("resources", {}).get("strategic", {}),
        "pre_endturn_warnings": snap.get("pre_endturn_warnings", []),
    }
    civ_types = {"UNIT_BUILDER", "UNIT_SETTLER", "UNIT_MILITARY_ENGINEER", "UNIT_NATURALIST", "UNIT_ARCHAEOLOGIST"}
    economy = {
        "schema": 5,
        "role": "economy",
        "turn": m.get("turn"),
        "meta": m,
        "era": snap.get("era", {}),
        "bomber_beeline": snap.get("bomber_beeline", {}),
        "empire_audit": snap.get("empire_audit", []),
        "cities": snap.get("cities", []),
        "captured_cities_pending": snap.get("captured_cities_pending", []),
        "civilian_units": [
            u for u in snap.get("units", [])
            if u.get("type") in civ_types or u.get("type", "").startswith("UNIT_GREAT_")
        ],
        "pillaged_improvements": snap.get("pillaged_improvements", []),
        "owned_resources_unimproved": snap.get("owned_resources_unimproved", []),
        "mineable_hills": snap.get("mineable_hills", []),
        "monopolies": snap.get("monopolies", {}),
        "babylon_eurekas": snap.get("babylon_eurekas", []),
        "resources": snap.get("resources", {}),
        "techs": snap.get("techs", {}),
        "civics": snap.get("civics", {}),
        "governors": snap.get("governors", {}),
        "great_people": snap.get("great_people", []),
        "pre_endturn_warnings": snap.get("pre_endturn_warnings", []),
    }
    diplomacy = {
        "schema": 5,
        "role": "diplomacy",
        "turn": m.get("turn"),
        "game_speed": m.get("game_speed"),
        "gold": m.get("gold"),
        "gpt": m.get("gpt"),
        "favor": m.get("favor"),
        "favor_per_turn": m.get("favor_per_turn"),
        "trade_active": m.get("trade_active"),
        "trade_cap": m.get("trade_cap"),
        "spy_status": snap.get("spy_status", {}),
        "resources": snap.get("resources", {}),
        "majors": snap.get("majors", []),
        "active_deals": snap.get("active_deals", []),
        "envoys_banked": snap.get("envoys_banked", 0),
        "city_states": snap.get("city_states", []),
        "barbarian_clans": snap.get("barbarian_clans", []),
        "trade_routes": snap.get("trade_routes", []),
        "spies_and_traders": [u for u in snap.get("units", []) if u.get("type") in ("UNIT_SPY", "UNIT_TRADER")],
        "victory_race": snap.get("victory_race", []),
        "victory_alerts": snap.get("victory_alerts", {}),
        "blockers": snap.get("blockers", []),
        "pre_endturn_warnings": snap.get("pre_endturn_warnings", []),
    }
    _atomic_write_json(os.path.join(run_dir, "slice_tactics.json"), tactics)
    _atomic_write_json(os.path.join(run_dir, "slice_economy.json"), economy)
    _atomic_write_json(os.path.join(run_dir, "slice_diplomacy.json"), diplomacy)


def unitstats_cmd(query):
    """Offline SQLite ground-truth lookup for units or techs (prevents guessing ranges/prereqs)."""
    env_db = os.environ.get("CIV6_SQLITE_PATH")
    cands = [env_db] if env_db and os.path.isfile(env_db) else []
    if not cands:
        cands = glob.glob(
            os.path.expandvars(r"%LOCALAPPDATA%\Firaxis Games\Sid Meier*Civilization VI*\Cache\DebugGameplay.sqlite")
        )
    if not cands:
        cands = glob.glob(
            os.path.expanduser("~/Library/Application Support/Sid Meier's Civilization VI/Cache/DebugGameplay.sqlite")
        )
    if not cands:
        cands = glob.glob(
            os.path.expanduser("~/.local/share/aspyr-media/Sid Meier's Civilization VI/Cache/DebugGameplay.sqlite")
        )
    if not cands:
        print("ERR:SQLITE_NOT_FOUND")
        return False
    conn = sqlite3.connect(cands[0])
    cur = conn.cursor()
    q = str(query or "").upper().strip()
    found = 0
    for r in cur.execute(
        """SELECT u.UnitType, u.Cost, u.Combat, u.RangedCombat, u.Bombard, u.Range, u.BaseMoves,
                  u.PrereqTech, u.PrereqDistrict, u.StrategicResource, x.ResourceMaintenanceType, x.ResourceMaintenanceAmount, x.ResourceCost
           FROM Units u LEFT JOIN Units_XP2 x ON u.UnitType = x.UnitType
           WHERE UPPER(u.UnitType) LIKE ? ORDER BY u.Cost""",
        (f"%{q}%",),
    ):
        found += 1
        print(
            f"UNIT_STAT|{r[0]}|CS={r[2]}|RCS={r[3]}|BM={r[4]}|Range={r[5]}|MV={r[6]}|"
            f"StdCost={r[1]}|MarathonCost={r[1]*3}|Tech={r[7]}|Dist={r[8]}|Res={r[9]}|ResCost={r[12]}|Maint={r[10]}:{r[11]}"
        )
    for r in cur.execute(
        """SELECT t.TechnologyType, t.Cost, t.EraType, b.BoostClass, b.NumItems, b.Unit1Type, b.BuildingType, b.DistrictType, b.ImprovementType, b.ResourceType
           FROM Technologies t LEFT JOIN Boosts b ON t.TechnologyType = b.TechnologyType
           WHERE UPPER(t.TechnologyType) LIKE ? ORDER BY t.Cost""",
        (f"%{q}%",),
    ):
        found += 1
        print(
            f"TECH_STAT|{r[0]}|Era={r[2]}|StdCost={r[1]}|MarathonCost={r[1]*3}|"
            f"Boost={r[3]}|n={r[4]}|u={r[5]}|b={r[6]}|d={r[7]}|imp={r[8]}|res={r[9]}"
        )
    conn.close()
    if found == 0:
        print(f"ERR:NO_MATCH|{query}")
        return False
    return True


def compute_pre_endturn_warnings(snap, skips_map=None, allow_unmoved=False):
    """Evaluate zero-false-positive pre-endturn warnings from a fresh v5 snapshot."""
    warns = []
    m = snap.get("meta", {})
    # 0. Unit loss / critical HP / ALL-UNITS-ACTED hard checks (v5!)
    ua = snap.get("unit_alerts", {})
    for lu in ua.get("lost_units", []):
        warns.append(("CRIT", f"UNIT_LOST|uid={lu['id']}|{lu['type']}|last=({lu['last_x']},{lu['last_y']})|prev_hp={lu['prev_hp']}"))
    war_pids = {mj["player_id"] for mj in snap.get("majors", []) if mj.get("at_war")}
    hostile_coords = [
        (vu["x"], vu["y"])
        for vu in snap.get("visible_units", [])
        if vu.get("owner_tag") in ("BARB", "ZOMBIE") or vu.get("player_id") in war_pids
    ]
    def _hex_dist_oddr(x1, y1, x2, y2):
        q1 = x1 - ((y1 - (y1 & 1)) // 2)
        q2 = x2 - ((y2 - (y2 & 1)) // 2)
        dq, dr = q1 - q2, y1 - y2
        return max(abs(dq), abs(dr), abs(dq + dr))
    our_city_coords = {(c["x"], c["y"]) for c in snap.get("cities", [])}
    unit_map = {u["id"]: u for u in snap.get("units", [])}
    for cu in ua.get("critical_hp", []):
        uobj = unit_map.get(cu["id"], {})
        mv_left = float(uobj.get("moves", 0.0))
        max_mv = float(uobj.get("max_moves", 2.0))
        acted = (mv_left < max_mv - 0.01) or (int(uobj.get("fortify_turns", 0)) >= 1) or (str(cu["id"]) in (skips_map or {}))
        adj_hostile = any(_hex_dist_oddr(cu["x"], cu["y"], hx, hy) <= 1 for hx, hy in hostile_coords)
        in_city = (cu["x"], cu["y"]) in our_city_coords
        if (mv_left <= 0.01) or (acted and (in_city or not adj_hostile)):
            warns.append(("HIGH", f"UNIT_LOW_HP_SAFE|uid={cu['id']}|{cu['type']}|hp={cu['hp']}|({cu['x']},{cu['y']})"))
        else:
            warns.append(("CRIT", f"UNIT_CRITICAL_HP|uid={cu['id']}|{cu['type']}|hp={cu['hp']}|({cu['x']},{cu['y']})"))
    unmoved, partial = compute_unmoved_units(snap, skips_map=skips_map)
    snap.setdefault("unit_alerts", {})["unmoved_units"] = unmoved
    if not allow_unmoved:
        for uu in unmoved:
            warns.append((
                "CRIT",
                f"UNMOVED_UNIT|uid={uu['id']}|{uu['type']}|({uu['x']},{uu['y']})|mv={uu['moves']:.1f}/{uu['max_moves']:.1f}|hp={uu['hp']} (move/act or `skip {uu['id']} <REASON>`)",
            ))
    for pu in partial:
        warns.append(("HIGH", f"PARTIAL_MOVES_LEFT|uid={pu['id']}|{pu['type']}|({pu['x']},{pu['y']})|mv={pu['moves']:.1f}/{pu['max_moves']:.1f}"))
    # 1. Empty build queues & damaged walls
    for c in snap.get("cities", []):
        if c.get("prod", "NONE") in ("NONE", "", "nil"):
            warns.append(("CRIT", f"EMPTY_BUILD_QUEUE|cid={c['id']}|{c['name']}"))
        if c.get("max_walls", 0) > 0 and c.get("walls", 0) < c.get("max_walls", 0):
            can_rep = bool(c.get("can_repair_walls", c.get("wall_repair_needed", False)))
            repairing = c.get("prod") == "PROJECT_REPAIR_OUTER_DEFENSES"
            if can_rep and (not repairing) and c.get("walls", 0) < int(0.75 * c.get("max_walls", 0)):
                warns.append(("CRIT", f"WALL_REPAIR_NEEDED|cid={c['id']}|{c['name']}|walls={c['walls']}/{c['max_walls']} (build {c['id']} project PROJECT_REPAIR_OUTER_DEFENSES)"))
            else:
                warns.append(("HIGH", f"WALL_DAMAGED|cid={c['id']}|{c['name']}|walls={c['walls']}/{c['max_walls']}|can_repair={can_rep}|repairing={repairing}"))
        if c.get("pillaged_districts") or c.get("pillaged_buildings"):
            warns.append(("HIGH", f"PILLAGED_TILE|cid={c['id']}|{c['name']}|{','.join(c['pillaged_districts'] + c['pillaged_buildings'])}"))
    # 2. Pillaged improvements (CRIT only if a Builder with remaining moves is on/adjacent to the tile and tile is uncontested)
    builders_with_mv = [
        u for u in snap.get("units", [])
        if u.get("type") == "UNIT_BUILDER" and float(u.get("moves", 0.0)) > 0.01
    ]
    for pi in snap.get("pillaged_improvements", []):
        pi_contested = any(_hex_dist_oddr(pi["x"], pi["y"], hx, hy) <= 1 for hx, hy in hostile_coords)
        can_repair_now = any(_hex_dist_oddr(pi["x"], pi["y"], b["x"], b["y"]) <= 1 for b in builders_with_mv)
        sev = "CRIT" if (can_repair_now and not pi_contested) else "HIGH"
        warns.append((sev, f"PILLAGED_TILE|({pi['x']},{pi['y']})|{pi['improvement_type']}|res={pi['resource_type']}"))
    # 3. Captured cities pending
    for cp in snap.get("captured_cities_pending", []):
        warns.append(("CRIT", f"CAPTURED_CITY_PENDING|cid={cp['id']}|{cp['name']}|({cp['x']},{cp['y']})"))
    # 4. Victory clock (includes @architect-run4 CULTURE_CLOCK >= 55% vs max_other_stay!)
    va = snap.get("victory_alerts", {})
    tc = va.get("top_culture_rival") if va else None
    our_stay = va.get("our_staycationers", 0) if va else 0
    if tc and (
        (tc["max_other_stay"] >= 10 and tc["tourists"] >= 0.55 * tc["max_other_stay"])
        or (our_stay >= 10 and tc["tourists"] >= 0.45 * our_stay)
    ):
        warns.append((
            "CRIT",
            f"VICTORY_CLOCK|CULTURE|{tc['civ']}:tour={tc['tourists']}/{tc['max_other_stay']}({int(tc['culture_ratio']*100)}%,ourStay={our_stay})",
        ))
    ts = va.get("top_science_rival") if va else None
    if ts and (ts["ly"] > 0 or ts["ly_pt"] > 0):
        warns.append(("CRIT", f"VICTORY_CLOCK|SCIENCE|{ts['civ']}:LY={ts['ly']}/{ts['ly_needed']}(+{ts['ly_pt']}/t,eta={ts['eta_turns']}t,SP={ts['spaceports']})"))
    td = va.get("top_diplo_rival") if va else None
    if td and td["dvp"] >= 14:
        warns.append(("CRIT", f"VICTORY_CLOCK|DIPLO|{td['civ']}:DVP={td['dvp']}/20"))
    # 5. Idle Builders, Traders, Spies, War Units
    at_war = any(mj.get("at_war") for mj in snap.get("majors", []))
    hostile_near = any(
        (vu.get("owner_tag") in ("BARB", "ZOMBIE") or any(mj["player_id"] == vu["player_id"] and mj["at_war"] for mj in snap.get("majors", [])))
        and vu.get("dist_to_city", 99) <= 6
        for vu in snap.get("visible_units", [])
    )
    queued_prods = {c.get("prod", "") for c in snap.get("cities", [])}
    for u in snap.get("units", []):
        ut = u.get("type", "")
        if u.get("can_promote"):
            opts_csv = ",".join(u.get("available_promotions", []))
            warns.append(("HIGH", f"UNIT_CAN_PROMOTE|uid={u['id']}|{ut}|({u['x']},{u['y']})|xp={u.get('xp',0)}/{u.get('xp_next',0)}|opts={opts_csv}"))
        if u.get("can_upgrade"):
            warns.append(("HIGH", f"UNIT_CAN_UPGRADE|uid={u['id']}|{ut}->{u.get('upgrade_target','')}|cost={u.get('upgrade_cost',0)}|({u['x']},{u['y']})"))
        if ut == "UNIT_BUILDER" and u.get("charges", 0) > 0 and u.get("moves", 0) >= u.get("max_moves", 2):
            warns.append(("HIGH", f"IDLE_BUILDER|uid={u['id']}|({u['x']},{u['y']})|chg={u['charges']}"))
        elif u.get("trader_idle"):
            warns.append(("HIGH", f"IDLE_TRADER|uid={u['id']}|({u['x']},{u['y']})"))
        elif ut == "UNIT_SPY" and u.get("spy_op", "NONE") == "NONE" and u.get("moves", 0) > 0:
            warns.append(("HIGH", f"IDLE_SPY|uid={u['id']}|({u['x']},{u['y']})"))
        elif (at_war or hostile_near) and not ut.startswith("UNIT_GREAT_") and ut not in (
            "UNIT_BUILDER", "UNIT_TRADER", "UNIT_SETTLER", "UNIT_SPY", "UNIT_MILITARY_ENGINEER",
            "UNIT_NATURALIST", "UNIT_ARCHAEOLOGIST", "UNIT_OBSERVATION_BALLOON", "UNIT_DRONE",
            "UNIT_BATTERING_RAM", "UNIT_SIEGE_TOWER", "UNIT_MEDIC", "UNIT_SUPPLY_CONVOY",
            "UNIT_APOSTLE", "UNIT_MISSIONARY", "UNIT_INQUISITOR", "UNIT_GURU", "UNIT_ROCK_BAND",
            "UNIT_CULTIST", "UNIT_SOOTHSAYER",
        ):
            if u.get("moves", 0) >= u.get("max_moves", 2) and u.get("hp", 100) >= 70 and u.get("fortify_turns", 0) == 0:
                warns.append(("HIGH", f"IDLE_WAR_UNIT|uid={u['id']}|{ut}|({u['x']},{u['y']})|hp={u['hp']}"))
    if m.get("trade_active", 0) < m.get("trade_cap", 0) and "UNIT_TRADER" not in queued_prods:
        if not any(u.get("trader_idle") for u in snap.get("units", [])):
            warns.append(("HIGH", f"OPEN_TRADE_SLOT|{m.get('trade_active', 0)}/{m.get('trade_cap', 0)}"))
    sc = snap.get("spy_status", {})
    if sc.get("cap", 0) > sc.get("active", 0) and "UNIT_SPY" not in queued_prods:
        warns.append(("HIGH", f"OPEN_SPY_SLOT|{sc.get('active', 0)}/{sc.get('cap', 0)}"))
    # 6. Empty policy slots (only once Code of Laws / >=1 civic is unlocked!) / unspent Governor titles / recruitable GP
    empty_pols = [s["slot"] for s in snap.get("civics", {}).get("policy_slots", []) if s.get("policy") == "EMPTY"]
    if empty_pols and snap.get("civics", {}).get("count", 0) > 0:
        warns.append(("HIGH", f"EMPTY_POLICY_SLOT|slots={empty_pols}"))
    if snap.get("governors", {}).get("available_titles", 0) > 0:
        warns.append(("HIGH", f"UNSPENT_GOV_TITLE|avail={snap['governors']['available_titles']}"))
    for gp in snap.get("great_people", []):
        if gp.get("can_recruit"):
            warns.append(("HIGH", f"RECRUITABLE_GP|{gp['class']}:{gp['individual']}"))
    # 7. Bankruptcy / capped strategic / high favor
    if m.get("gold", 0) < 100 and m.get("gpt", 0) < 0:
        warns.append(("CRIT", f"BANKRUPTCY_RISK|Gold={m.get('gold', 0):.1f}|GPT={m.get('gpt', 0):+.1f}"))
    for rname, rv in snap.get("resources", {}).get("strategic", {}).items():
        if rv.get("cap", 0) > 0 and rv.get("amount", 0) >= rv["cap"] and rv.get("per_turn", 0) > 0:
            warns.append(("MED", f"STRAT_CAPPED|{rname.replace('RESOURCE_', '')}={rv['amount']}/{rv['cap']}(+{rv['per_turn']}/t)"))
    if m.get("favor", 0) >= 100:
        warns.append(("MED", f"HIGH_FAVOR_UNSOLD|favor={m.get('favor', 0)}"))
    return warns


def pre_endturn_check(c, strict=False, force=False, allow_unmoved=False, verify_only=False):
    snap = export_snapshot(c, quiet=True, update_prev=False)
    target_path = os.environ.get("CIV6_SNAPSHOT_PATH", SNAPSHOT_JSON_PATH)
    run_dir = _run_dir_for(target_path)
    skips = _load_turn_skips(run_dir, snap.get("meta", {}).get("turn", 0))
    warns = compute_pre_endturn_warnings(snap, skips_map=skips, allow_unmoved=allow_unmoved)
    snap["pre_endturn_warnings"] = [f"{sev}:{msg}" for sev, msg in warns]
    _atomic_write_json(target_path, snap)
    write_role_slices(snap, run_dir)
    for sev, msg in warns:
        print(f"WARN:{sev}:{msg}")
    crit_warns = [w for w in warns if w[0] == "CRIT"]
    if verify_only:
        if crit_warns:
            print(f"VERIFY_FAIL|crit={len(crit_warns)}|total={len(warns)}")
            return False
        print(f"VERIFY_OK|crit=0|total={len(warns)}")
        return True
    if strict and crit_warns and not force:
        print(f"PRE_ENDTURN_BLOCKED|crit={len(crit_warns)}|total={len(warns)} (pass --force to override)")
        return False
    return True


def _print_export_output(snap, target_path):
    print_snapshot_summary(snap, out_path=target_path)
    ua = snap.get("unit_alerts", {})
    for lu in ua.get("lost_units", []):
        print(f"CRIT:UNIT_LOST|uid={lu['id']}|{lu['type']}|last=({lu['last_x']},{lu['last_y']})|prev_hp={lu['prev_hp']}")
    for cu in ua.get("critical_hp", []):
        print(f"CRIT:UNIT_CRITICAL_HP|uid={cu['id']}|{cu['type']}|hp={cu['hp']}|({cu['x']},{cu['y']})")
    bs = snap.get("bomber_beeline", {})
    if bs:
        print(f"BOMBER_NEXT|{bs['next_milestone']}|Faith={bs['faith_for_naturalist']}")
    for ea in snap.get("empire_audit", []):
        print(f"AUDIT|{ea}")


def should_auto_next_turn(prev_snap, cur_snap, stop_turn=None):
    """Return (can_auto_next: bool, reason: str).
    Auto-advances ONLY when the new turn is genuinely empty ("Next Turn" ready)
    with ZERO blockers, ZERO CRIT/unmoved units, ZERO active wars/visible hostiles,
    ZERO unit HP drops/ready heals/promotions/upgrades, and ZERO empire deltas.
    """
    pm = prev_snap.get("meta", {}) if prev_snap else {}
    cm = cur_snap.get("meta", {}) if cur_snap else {}
    prev_turn = int(pm.get("turn") or 0)
    cur_turn = int(cm.get("turn") or 0)

    if not cm.get("turn_active", False):
        return False, "TURN_NOT_ACTIVE"
    if cur_turn <= prev_turn:
        return False, f"TURN_NOT_ADVANCED:T{prev_turn}->T{cur_turn}"
    if stop_turn is not None and cur_turn >= int(stop_turn):
        return False, f"STOP_TURN_REACHED:T{cur_turn}"

    # 1. Civ 6 UI engine readiness: "Next Turn" button must be genuinely ready
    if not cur_snap.get("can_end_turn", False):
        return False, "UI_CAN_END_TURN_FALSE"
    blockers = cur_snap.get("blockers") or []
    if blockers:
        btypes = ",".join(str(b.get("type", "BLK")) for b in blockers[:3])
        return False, f"BLOCKERS:{btypes}"

    # 2. Zero CRIT warnings & zero unmoved units (strict fresh-turn skips={})
    warns = compute_pre_endturn_warnings(cur_snap, skips_map={}, allow_unmoved=False)
    crit_warns = [w[1].split("|")[0] for w in warns if w[0] == "CRIT"]
    if crit_warns:
        return False, f"CRIT_WARNINGS:{','.join(crit_warns[:4])}"

    # 3. Never auto-skip during active major war or when ANY hostile unit is visible
    war_pids = {mj["player_id"] for mj in cur_snap.get("majors", []) if mj.get("at_war")}
    if war_pids:
        return False, f"AT_WAR:{','.join(f'P{p}' for p in sorted(war_pids))}"
    hostile_vis = [
        vu for vu in cur_snap.get("visible_units", [])
        if vu.get("owner_tag") in ("BARB", "ZOMBIE") or vu.get("player_id") in war_pids
    ]
    if hostile_vis:
        h = hostile_vis[0]
        return False, f"HOSTILE_VISIBLE:{h.get('owner_tag')}:{h.get('type')}@({h.get('x')},{h.get('y')})[n={len(hostile_vis)}]"

    # 4. Unit wake-ups: promotion, upgrade, idle civilian/trader/spy, new unit, HP drop, or healed >= 95
    prev_units = {u["id"]: u for u in (prev_snap.get("units", []) if prev_snap else [])}
    for u in cur_snap.get("units", []):
        uid = u["id"]
        ut = u.get("type", "")
        hp = int(u.get("hp", 100))
        if u.get("can_promote"):
            return False, f"UNIT_CAN_PROMOTE:uid={uid}:{ut}"
        if u.get("can_upgrade"):
            return False, f"UNIT_CAN_UPGRADE:uid={uid}:{ut}->{u.get('upgrade_target', '')}"
        if u.get("trader_idle"):
            return False, f"IDLE_TRADER:uid={uid}"
        if ut == "UNIT_BUILDER" and int(u.get("charges", 0)) > 0 and float(u.get("moves", 0.0)) > 0.01:
            return False, f"IDLE_BUILDER:uid={uid}"
        if ut == "UNIT_SETTLER" and float(u.get("moves", 0.0)) > 0.01:
            return False, f"IDLE_SETTLER:uid={uid}"
        if ut == "UNIT_SPY" and u.get("spy_op", "NONE") in ("NONE", "") and float(u.get("moves", 0.0)) > 0.01:
            return False, f"IDLE_SPY:uid={uid}"
        pu = prev_units.get(uid)
        if pu is None:
            return False, f"NEW_UNIT_SPAWNED:uid={uid}:{ut}"
        prev_hp = int(pu.get("hp", 100))
        if hp < prev_hp:
            return False, f"UNIT_TOOK_DAMAGE:uid={uid}:{ut}:{prev_hp}->{hp}"
        if prev_hp < 95 and hp >= 95:
            return False, f"UNIT_HEALED_READY:uid={uid}:{ut}:{prev_hp}->{hp}"

    # 5. Strategic / Diplomacy / Economy triggers
    if int(cur_snap.get("envoys_banked", 0)) > 0:
        return False, f"ENVOYS_BANKED:{cur_snap['envoys_banked']}"
    if int(cur_snap.get("governors", {}).get("available_titles", 0)) > 0:
        return False, f"GOV_TITLE_AVAIL:{cur_snap['governors']['available_titles']}"
    for gp in cur_snap.get("great_people", []):
        if gp.get("can_recruit"):
            return False, f"RECRUITABLE_GP:{gp.get('class')}:{gp.get('individual')}"
    if int(cur_snap.get("civics", {}).get("policy_unlock_cost", -1)) == 0 and int(cur_snap.get("civics", {}).get("count", 0)) > 0:
        return False, "FREE_POLICY_SWAP_READY"
    empty_pols = [s["slot"] for s in cur_snap.get("civics", {}).get("policy_slots", []) if s.get("policy") == "EMPTY"]
    if empty_pols and int(cur_snap.get("civics", {}).get("count", 0)) > 0:
        return False, f"EMPTY_POLICY_SLOT:{empty_pols}"
    if cm.get("researching_tech", "NONE") in ("NONE", "", "nil"):
        return False, "NO_TECH_SELECTED"
    if cm.get("progressing_civic", "NONE") in ("NONE", "", "nil"):
        return False, "NO_CIVIC_SELECTED"
    if int(cm.get("trade_active", 0)) < int(cm.get("trade_cap", 0)) and (
        int(pm.get("trade_active", 0)) >= int(pm.get("trade_cap", 0))
        or int(cm.get("trade_cap", 0)) > int(pm.get("trade_cap", 0))
    ):
        return False, f"OPEN_TRADE_SLOT:{cm.get('trade_active')}/{cm.get('trade_cap')}"

    # 6. Any empire delta vs prev_snap (tech/civic/era/city/contact/deal/camp/suzerain/pillage/prod)
    if int(cur_snap.get("techs", {}).get("count", 0)) != int(prev_snap.get("techs", {}).get("count", 0)):
        return False, f"TECH_UNLOCKED:{prev_snap.get('techs', {}).get('count', 0)}->{cur_snap.get('techs', {}).get('count', 0)}"
    if int(cur_snap.get("civics", {}).get("count", 0)) != int(prev_snap.get("civics", {}).get("count", 0)):
        return False, f"CIVIC_UNLOCKED:{prev_snap.get('civics', {}).get('count', 0)}->{cur_snap.get('civics', {}).get('count', 0)}"
    if int(cur_snap.get("era", {}).get("current_era", -1)) != int(prev_snap.get("era", {}).get("current_era", -1)):
        return False, f"ERA_CHANGED:{cur_snap.get('era', {}).get('current_era')}"
    if len(cur_snap.get("cities", [])) != len(prev_snap.get("cities", [])):
        return False, f"CITY_COUNT_CHANGED:{len(prev_snap.get('cities', []))}->{len(cur_snap.get('cities', []))}"
    if len(cur_snap.get("majors", [])) != len(prev_snap.get("majors", [])):
        return False, f"NEW_MAJOR_CONTACT:{len(prev_snap.get('majors', []))}->{len(cur_snap.get('majors', []))}"
    if len(cur_snap.get("city_states", [])) != len(prev_snap.get("city_states", [])):
        return False, f"NEW_CITY_STATE:{len(prev_snap.get('city_states', []))}->{len(cur_snap.get('city_states', []))}"
    if len(cur_snap.get("active_deals", [])) != len(prev_snap.get("active_deals", [])):
        return False, f"ACTIVE_DEALS_CHANGED:{len(prev_snap.get('active_deals', []))}->{len(cur_snap.get('active_deals', []))}"
    if len(cur_snap.get("barbarian_camps", [])) != len(prev_snap.get("barbarian_camps", [])):
        return False, f"BARB_CAMPS_CHANGED:{len(prev_snap.get('barbarian_camps', []))}->{len(cur_snap.get('barbarian_camps', []))}"
    if len(cur_snap.get("pillaged_improvements", [])) > len(prev_snap.get("pillaged_improvements", [])):
        return False, "NEW_PILLAGED_IMPROVEMENT"

    prev_suz = {cs["player_id"]: cs.get("suzerain_pid") for cs in (prev_snap.get("city_states", []) if prev_snap else [])}
    for cs in cur_snap.get("city_states", []):
        if cs["player_id"] in prev_suz and cs.get("suzerain_pid") != prev_suz[cs["player_id"]]:
            return False, f"SUZERAIN_CHANGED:CS{cs['player_id']}:{prev_suz[cs['player_id']]}->{cs.get('suzerain_pid')}"

    prev_cities = {c["id"]: c for c in (prev_snap.get("cities", []) if prev_snap else [])}
    for c in cur_snap.get("cities", []):
        pc = prev_cities.get(c["id"])
        if pc is None:
            return False, f"NEW_CITY:cid={c['id']}:{c.get('name')}"
        if int(c.get("hp", 200)) < int(pc.get("hp", 200)):
            return False, f"CITY_TOOK_DAMAGE:cid={c['id']}:{c.get('name')}:{pc.get('hp')}->{c.get('hp')}"
        if (
            len(c.get("pillaged_districts", [])) > len(pc.get("pillaged_districts", []))
            or len(c.get("pillaged_buildings", [])) > len(pc.get("pillaged_buildings", []))
        ):
            return False, f"CITY_PILLAGED:cid={c['id']}:{c.get('name')}"
        if c.get("prod") != pc.get("prod"):
            return False, f"CITY_PROD_CHANGED:cid={c['id']}:{c.get('name')}:{pc.get('prod')}->{c.get('prod')}"

    return True, "EMPTY_TURN_SAFE"


def export_snapshot(c, out_path=None, quiet=False, update_prev=True):
    target_path = out_path or os.environ.get("CIV6_SNAPSHOT_PATH", SNAPSHOT_JSON_PATH)
    run_dir = _run_dir_for(target_path)
    lines = c.write_game(SNAPSHOT_LUA, timeout=15.0)
    snap = parse_snapshot_lines(lines)
    lost_units, critical_hp = check_unit_deltas(snap, run_dir, update_prev=update_prev)
    skips = _load_turn_skips(run_dir, snap.get("meta", {}).get("turn", 0))
    unmoved, _ = compute_unmoved_units(snap, skips_map=skips)
    snap["unit_alerts"] = {
        "lost_units": lost_units,
        "critical_hp": critical_hp,
        "unmoved_units": unmoved,
    }
    bomber_state, emp_audit = compute_bomber_and_audit(snap)
    snap["bomber_beeline"] = bomber_state
    snap["empire_audit"] = emp_audit
    _atomic_write_json(target_path, snap)
    write_role_slices(snap, run_dir)
    _write_heartbeat("snapshot", state="running", turn=snap.get("meta", {}).get("turn"))
    if not quiet:
        _print_export_output(snap, target_path)
    return snap


def close_popups(c, skip_diplomacy=False):
    if _NO_CLOSE_UI_GLOBAL:
        return
    for idx, name in c.states.items():
        if name in ("DiplomacyActionView", "DiplomacyDealView") and skip_diplomacy:
            continue
        if name == "DiplomacyActionView":
            c.execute(
                idx,
                "if not ContextPtr:IsHidden() then "
                "if ms_ActiveSessionID and ms_ActiveSessionID >= 0 then "
                "pcall(function() DiplomacyManager.AddResponse(ms_ActiveSessionID, Game.GetLocalPlayer(), 'NEGATIVE') end); "
                "pcall(function() DiplomacyManager.CloseSession(ms_ActiveSessionID) end); "
                "end; if Close then Close() end end",
            )
        elif name == "DiplomacyDealView":
            c.execute(
                idx,
                "if not ContextPtr:IsHidden() then if OnRefuseDeal then OnRefuseDeal() elseif Close then Close() end end",
            )
        elif name == "CreateCorporationPopup":
            c.execute(
                idx,
                "if ContextPtr and not ContextPtr:IsHidden() then if OnConfirm then OnConfirm() elseif OnClose then OnClose() end end",
            )
        elif name == "InGamePopup":
            c.execute(idx, "for _i = 1, 5 do if OnClosePopup then OnClosePopup() else break end end")
        elif name in POPUP_STATES:
            c.execute(
                idx,
                "for _i = 1, 5 do if ContextPtr and not ContextPtr:IsHidden() then "
                "if OnClose then OnClose() elseif OnContinue then OnContinue() elseif Close then Close() "
                "elseif OnClosePopup then OnClosePopup() end else break end end",
            )

    dip_tail = ""
    if not skip_diplomacy:
        dip_tail = '''
for i = 0, 62 do
    if i ~= me and Players[i] and Players[i]:IsAlive() then
        local sid = DiplomacyManager.FindOpenSessionID(me, i)
        if sid and sid >= 0 then
            pcall(function() DiplomacyManager.AddResponse(sid, me, "NEGATIVE") end)
            pcall(function() DiplomacyManager.CloseSession(sid) end)
            print("AUTO_CLOSED_DIP|" .. i .. "|" .. tostring(PlayerConfigurations[i]:GetCivilizationTypeName()))
        end
    end
end'''
    c.write_game(
        f'''
local me = Game.GetLocalPlayer()
pcall(function() LuaEvents.HistoricMoments_Close() end)
for _, nid in ipairs(NotificationManager.GetList(me) or {{}}) do
    local e = NotificationManager.Find(me, nid)
    if e and not e:IsDismissed() and e:GetTypeName() == "NOTIFICATION_WORLD_CONGRESS_RESULTS" then
        NotificationManager.Dismiss(me, nid)
    end
end{dip_tail}'''
    )


def get_summary(c):
    return c.read_game(SUMMARY_LUA, timeout=8.0)


def check_blockers(c):
    return c.write_game(
        '''
local me = Game.GetLocalPlayer()
local list = NotificationManager.GetList(me)
if list then
    for _, nid in ipairs(list) do
        local e = NotificationManager.Find(me, nid)
        if e and not e:IsDismissed() then
            local bt = e:GetEndTurnBlocking()
            if bt and bt ~= 0 then
                local tn = "BLK_" .. tostring(bt)
                for k, v in pairs(EndTurnBlockingTypes) do if v == bt then tn = k; break end end
                print("BLOCKER|" .. tn .. "|" .. tostring(e:GetMessage()))
            end
        end
    end
end
print("CAN_END=" .. tostring(UI.CanEndTurn()))'''
    )


def _run_lua_lines(c, lua_code, sleep_s=0.45, timeout=8.0):
    out = c.write_game(lua_code, timeout=timeout)
    for l in out:
        if l.strip():
            print(l)
    if sleep_s > 0:
        time.sleep(sleep_s)
    return out


def _finish_mutation(c, close_ui=True, skip_diplomacy=False, no_snap=False):
    if close_ui:
        close_popups(c, skip_diplomacy=skip_diplomacy)
    if not no_snap:
        return export_snapshot(c)
    return None


def _get_current_turn_fast(c):
    out = c.write_game(
        "print('TNOW|' .. tostring(Game.GetCurrentGameTurn()) .. '|' .. tostring(Players[Game.GetLocalPlayer()]:IsTurnActive()))",
        timeout=4.0,
    )
    for l in out:
        if l.startswith("TNOW|"):
            p = l.split("|")
            return int(p[1]), p[2] == "true"
    return None, False


def end_turn_and_wait(c, max_wait=45.0, poll_s=0.25, return_summary=False):
    turn_before, _ = _get_current_turn_fast(c)
    _write_heartbeat("end_turn", state="running", turn=turn_before)
    c.write_game("UI.RequestAction(ActionTypes.ACTION_ENDTURN)")
    t0 = time.time()
    last_popup_t = t0
    last_hb_t = t0
    while time.time() - t0 < max_wait:
        time.sleep(poll_s)
        cur_t, is_act = _get_current_turn_fast(c)
        if turn_before is not None and cur_t is not None and cur_t > turn_before and is_act:
            _write_heartbeat("end_turn_done", state="running", turn=cur_t)
            close_popups(c)
            return get_summary(c) if return_summary else []
        if time.time() - last_hb_t >= 5.0:
            _write_heartbeat("end_turn_wait", state="running", turn=cur_t or turn_before)
            last_hb_t = time.time()
        if time.time() - last_popup_t >= 3.0:
            close_popups(c)
            last_popup_t = time.time()
    close_popups(c)
    return get_summary(c) if return_summary else []


def governor_cmd(c, action, gov_type, arg2=None, arg3=None):
    action = action.lower().strip()
    gov_clean = str(gov_type).strip()
    if not gov_clean.startswith("GOVERNOR_"):
        raise ValueError(f"Invalid GovernorType: {gov_clean}")

    if action == "appoint":
        _run_lua_lines(
            c,
            f'''
local me = Game.GetLocalPlayer()
local row = GameInfo.Governors[{_lua_quote(gov_clean)}]
assert(row and type(row.Index) == "number" and row.Index >= 0 and row.Index < 30, "BAD_GOV_INDEX")
local pg = Players[me]:GetGovernors()
if pg:HasGovernor(row.Hash) then
    print("OK:GOV_ALREADY_APPOINTED|" .. row.GovernorType .. "|idx=" .. tostring(row.Index))
else
    local avail = (pg:GetGovernorPoints() or 0) - (pg:GetGovernorPointsSpent() or 0)
    assert(avail >= 1, "NO_GOV_TITLES_AVAILABLE|avail=" .. tostring(avail))
    UI.RequestPlayerOperation(me, PlayerOperations.APPOINT_GOVERNOR, {{[PlayerOperations.PARAM_GOVERNOR_TYPE] = row.Index}})
    print("OK:GOV_APPOINTED|" .. row.GovernorType .. "|idx=" .. tostring(row.Index))
end''',
            sleep_s=0.5,
        )
        if arg2 is not None and str(arg2).strip() not in ("", "-", "none", "NONE"):
            time.sleep(0.8)
            owner_id = int(arg3) if arg3 is not None else 0
            city_id = int(arg2)
            _run_lua_lines(
                c,
                f'''
local me = Game.GetLocalPlayer()
local row = GameInfo.Governors[{_lua_quote(gov_clean)}]
assert(row and type(row.Index) == "number" and row.Index >= 0 and row.Index < 30, "BAD_GOV_INDEX")
UI.RequestPlayerOperation(me, PlayerOperations.ASSIGN_GOVERNOR, {{
    [PlayerOperations.PARAM_GOVERNOR_TYPE] = row.Index,
    [PlayerOperations.PARAM_PLAYER_ONE] = {owner_id},
    [PlayerOperations.PARAM_CITY_DEST] = {city_id},
}})
print("OK:GOV_ASSIGNED|" .. row.GovernorType .. "|idx=" .. tostring(row.Index) .. "|owner={owner_id}|city={city_id}")''',
                sleep_s=0.5,
            )
        return _finish_mutation(c)

    if action == "assign":
        if arg2 is None:
            raise ValueError("Usage: turn_helper.py governor assign <GOVERNOR_TYPE> <city_id> [owner_id=0]")
        city_id = int(arg2)
        owner_id = int(arg3) if arg3 is not None else 0
        _run_lua_lines(
            c,
            f'''
local me = Game.GetLocalPlayer()
local row = GameInfo.Governors[{_lua_quote(gov_clean)}]
assert(row and type(row.Index) == "number" and row.Index >= 0 and row.Index < 30, "BAD_GOV_INDEX")
assert(Players[me]:GetGovernors():HasGovernor(row.Hash), "GOV_NOT_APPOINTED")
UI.RequestPlayerOperation(me, PlayerOperations.ASSIGN_GOVERNOR, {{
    [PlayerOperations.PARAM_GOVERNOR_TYPE] = row.Index,
    [PlayerOperations.PARAM_PLAYER_ONE] = {owner_id},
    [PlayerOperations.PARAM_CITY_DEST] = {city_id},
}})
print("OK:GOV_ASSIGNED|" .. row.GovernorType .. "|idx=" .. tostring(row.Index) .. "|owner={owner_id}|city={city_id}")''',
            sleep_s=0.5,
        )
        return _finish_mutation(c)

    if action == "promote":
        if arg2 is None:
            raise ValueError("Usage: turn_helper.py governor promote <GOVERNOR_TYPE> <PROMOTION_TYPE>")
        promo_clean = str(arg2).strip()
        if not promo_clean.startswith("GOVERNOR_PROMOTION_"):
            raise ValueError(f"Invalid GovernorPromotionType: {promo_clean}")
        _run_lua_lines(
            c,
            f'''
local me = Game.GetLocalPlayer()
local gRow = GameInfo.Governors[{_lua_quote(gov_clean)}]
local pRow = GameInfo.GovernorPromotions[{_lua_quote(promo_clean)}]
assert(gRow and type(gRow.Index) == "number" and gRow.Index >= 0 and gRow.Index < 30, "BAD_GOV_INDEX")
assert(pRow and type(pRow.Index) == "number" and pRow.Index >= 0 and pRow.Index < 100, "BAD_PROMO_INDEX")
local pg = Players[me]:GetGovernors()
assert(pg:HasGovernor(gRow.Hash), "GOV_NOT_APPOINTED")
local avail = (pg:GetGovernorPoints() or 0) - (pg:GetGovernorPointsSpent() or 0)
assert(avail >= 1, "NO_GOV_TITLES_AVAILABLE|avail=" .. tostring(avail))
UI.RequestPlayerOperation(me, PlayerOperations.PROMOTE_GOVERNOR, {{
    [PlayerOperations.PARAM_GOVERNOR_TYPE] = gRow.Index,
    [PlayerOperations.PARAM_GOVERNOR_PROMOTION_TYPE] = pRow.Index,
}})
print("OK:GOV_PROMOTED|" .. gRow.GovernorType .. "|promo=" .. pRow.GovernorPromotionType)''',
            sleep_s=0.5,
        )
        return _finish_mutation(c)

    raise ValueError(f"Unknown governor action '{action}'. Use appoint | assign | promote.")


def run_only(c, lua_code, sleep_s=0.45, close_ui=True, skip_diplomacy=False, no_snap=False):
    _assert_no_crash_lua(lua_code)
    if lua_code and lua_code.strip():
        _run_lua_lines(c, lua_code, sleep_s=sleep_s)
    return _finish_mutation(c, close_ui=close_ui, skip_diplomacy=skip_diplomacy, no_snap=no_snap)


def act_and_end(c, lua_code, max_wait=45.0, sleep_s=0.45, auto_fortify=False, strict=False, force=False, no_check=False):
    _assert_no_crash_lua(lua_code)
    if lua_code and lua_code.strip():
        _run_lua_lines(c, lua_code, sleep_s=sleep_s)

    chk = c.write_game(CHECK_BLOCKERS_ONLY_LUA, timeout=6.0)
    status = "READY_NOW"
    for l in chk:
        if l.startswith("HARD_BLK|"):
            print(l)
        elif l.startswith("CHECK_STATUS|"):
            status = l.split("|")[1]

    if status == "HARD_BLOCKER":
        close_popups(c)
        print("HARD_BLOCKERS_REMAIN:")
        export_snapshot(c)
        return
    if status == "UNITS_UNMOVED":
        if not auto_fortify:
            close_popups(c)
            print("UNITS_UNMOVED_STOP (pass --fortify only for peaceful skipping)")
            export_snapshot(c)
            return
        _run_lua_lines(c, FORTIFY_REMAINING_LUA, sleep_s=0.2, timeout=6.0)

    if not no_check:
        if not pre_endturn_check(c, strict=strict, force=force):
            return

    end_turn_and_wait(c, max_wait=max_wait, poll_s=0.25)
    export_snapshot(c)


def faststep(c, max_turns=4, lua_code="", max_wait=45.0):
    _assert_no_crash_lua(lua_code)
    max_turns = max(1, min(int(max_turns), 10))
    turns_advanced = 0
    stop_reason = "MAX_TURNS"

    def _check_fs():
        out = c.write_game(FASTSTEP_CHECK_LUA, timeout=6.0)
        met = set()
        reasons = []
        for l in out:
            if l.startswith("FS_MET|"):
                raw = l.split("|", 1)[1].strip()
                if raw:
                    met = set(raw.split(","))
            elif l.startswith("FS_REASONS|"):
                raw = l.split("|", 1)[1].strip()
                if raw:
                    reasons = [r for r in raw.split(",") if r]
        return met, reasons

    met_before, _ = _check_fs()

    if lua_code and lua_code.strip():
        _run_lua_lines(c, lua_code, sleep_s=0.45)
        _, reasons0 = _check_fs()
        if any(r.startswith("HARD_BLK:") or r.startswith("AT_WAR:") or r == "CAPTURED_CITY_PENDING" for r in reasons0):
            close_popups(c)
            print(f"FASTSTEP_STOP|turns_advanced=0|reason={';'.join(reasons0[:6])}")
            export_snapshot(c)
            return
        chk = c.write_game(CHECK_BLOCKERS_ONLY_LUA, timeout=6.0)
        if any("UNITS_UNMOVED" in l for l in chk):
            _run_lua_lines(c, FORTIFY_REMAINING_LUA, sleep_s=0.2, timeout=6.0)
        end_turn_and_wait(c, max_wait=max_wait, poll_s=0.25)
        turns_advanced += 1

    while turns_advanced < max_turns:
        met_now, reasons = _check_fs()
        new_met = sorted(met_now - met_before)
        if new_met:
            reasons.append("NEW_MET:" + ",".join(new_met))
        if reasons:
            stop_reason = ";".join(reasons[:6])
            break
        end_turn_and_wait(c, max_wait=max_wait, poll_s=0.25)
        turns_advanced += 1

    close_popups(c)
    print(f"FASTSTEP_STOP|turns_advanced={turns_advanced}|reason={stop_reason}")
    export_snapshot(c)


# --- Firaxis-Verified Action SDK Subcommands ---

def deal_scan(c, pid=None):
    target_cond = f"(i == {int(pid)})" if pid is not None else "true"
    _run_lua_lines(
        c,
        f'''
local me = Game.GetLocalPlayer()
local dip = Players[me]:GetDiplomacy()
local myRes = Players[me]:GetResources()
local myFavor = Players[me].GetFavor and (Players[me]:GetFavor() or 0) or 0
for i = 0, 62 do
    if i ~= me and {target_cond} and Players[i] and Players[i]:IsAlive() and Players[i]:IsMajor() and dip:HasMet(i) then
        local civ = tostring(PlayerConfigurations[i]:GetCivilizationTypeName()):gsub("CIVILIZATION_", "")
        local ot = Players[i]:GetTreasury()
        local g = ot:GetGoldBalance()
        local gpt = ot:GetGoldYield() - ot:GetTotalMaintenance()
        local war = dip:IsAtWarWith(i)
        local stName = "UNKNOWN"
        pcall(function()
            local stIdx = Players[i]:GetDiplomaticAI():GetDiplomaticStateIndex(me)
            stName = GameInfo.DiplomaticStates[stIdx] and GameInfo.DiplomaticStates[stIdx].StateType:gsub("DIPLO_STATE_", "") or tostring(stIdx)
        end)
        print(string.format("DEAL_SCAN_AI|P%d|%s|war=%s|state=%s|Gold=%.1f|GPT=%.1f", i, civ, tostring(war), stName, g, gpt))
        if not war then
            local canLux, canStrat, aiSellRes = {{}}, {{}}, {{}}
            local oRes = Players[i]:GetResources()
            pcall(function()
                local items = DealManager.GetPossibleDealItems(me, i, DealItemTypes.RESOURCES)
                for _, it in ipairs(items or {{}}) do
                    if it.MaxAmount and it.MaxAmount > 0 then
                        local rIdx = it.ForType ~= nil and it.ForType or it.SubType
                        local rRow = GameInfo.Resources[rIdx]
                        local rName = (rRow and rRow.ResourceType) or tostring(it.ForTypeName or rIdx)
                        local shortN = rName:gsub("RESOURCE_", "")
                        if rRow and rRow.ResourceClassType == "RESOURCECLASS_STRATEGIC" then
                            local aiCap = oRes and oRes.GetResourceStockpileCap and (oRes:GetResourceStockpileCap(rRow.Index) or 0) or 0
                            local aiAmt = oRes and oRes.GetResourceAmount and (oRes:GetResourceAmount(rRow.Index) or 0) or 0
                            local head = aiCap > 0 and math.max(0, aiCap - aiAmt) or it.MaxAmount
                            local trueMax = math.min(it.MaxAmount, head)
                            if trueMax > 0 then
                                table.insert(canStrat, string.format("%s(max=%d)", shortN, trueMax))
                            else
                                table.insert(canStrat, string.format("%s(AI_CAPPED:%d/%d)", shortN, aiAmt, aiCap))
                            end
                        else
                            table.insert(canLux, string.format("%s(max=%d)", shortN, it.MaxAmount))
                        end
                    end
                end
            end)
            pcall(function()
                local oItems = DealManager.GetPossibleDealItems(i, me, DealItemTypes.RESOURCES)
                for _, it in ipairs(oItems or {{}}) do
                    if it.MaxAmount and it.MaxAmount > 0 then
                        local rIdx = it.ForType ~= nil and it.ForType or it.SubType
                        local rRow = GameInfo.Resources[rIdx]
                        local rName = (rRow and rRow.ResourceType) or tostring(it.ForTypeName or rIdx)
                        table.insert(aiSellRes, string.format("%s(max=%d)", rName:gsub("RESOURCE_", ""), it.MaxAmount))
                    end
                end
            end)
            print("  BUYABLE_LUX|" .. (next(canLux) and table.concat(canLux, ",") or "NONE"))
            print("  BUYABLE_STRAT|" .. (next(canStrat) and table.concat(canStrat, ",") or "NONE"))
            if next(aiSellRes) then
                print("  AI_FOR_SALE|" .. table.concat(aiSellRes, ","))
            end
            local aiGoldMax, aiGptMax = 0, 0
            pcall(function()
                local gi = DealManager.GetPossibleDealItems(i, me, DealItemTypes.GOLD)
                for _, it in ipairs(gi or {{}}) do
                    if (it.Duration or 0) == 0 then aiGoldMax = math.max(aiGoldMax, it.MaxAmount or 0)
                    else aiGptMax = math.max(aiGptMax, it.MaxAmount or 0) end
                end
            end)
            print(string.format("  OUR_FAVOR=%d|AI_MAX_LUMP=%d|AI_MAX_GPT=%d", myFavor, aiGoldMax, aiGptMax))
            metCnt = (metCnt or 0) + 1
        end
    end
end
print("DEAL_SCAN_MET=" .. tostring(metCnt or 0))''',
        sleep_s=0.1,
    )


def _infer_deal_kind_and_item(kind, item_type):
    k = str(kind).lower().strip()
    if k in ("luxury", "strategic", "favor", "open_borders"):
        return k, item_type
    # Auto-infer when caller passed a resource name directly (e.g. `deal sell 11 horses 70` or `deal sell 11 RESOURCE_FURS`)
    cand = (item_type if k == "resource" and item_type else kind).upper().strip()
    if not cand.startswith("RESOURCE_"):
        cand = "RESOURCE_" + cand
    strat_set = {
        "RESOURCE_HORSES", "RESOURCE_IRON", "RESOURCE_NITER",
        "RESOURCE_COAL", "RESOURCE_OIL", "RESOURCE_ALUMINUM", "RESOURCE_URANIUM",
    }
    inferred_kind = "strategic" if cand in strat_set else "luxury"
    return inferred_kind, cand


def _close_deal_session(c, pid):
    _run_lua_lines(
        c,
        f"local me=Game.GetLocalPlayer(); DealManager.ClearWorkingDeal(DealDirection.OUTGOING, me, {int(pid)}); "
        f"local s=DiplomacyManager.FindOpenSessionID(me,{int(pid)}); if s and s>=0 then DiplomacyManager.CloseSession(s) end",
        sleep_s=0.1,
    )


def deal_sell(
    c,
    pid,
    kind,
    item_type=None,
    amount=None,
    lump_only=False,
    gpt_only=False,
    min_val=50,
    allow_critical=False,
    dry_run=False,
    no_snap=False,
):
    pid = int(pid)
    raw_k = str(kind).lower().strip()
    if raw_k not in ("luxury", "strategic", "favor", "open_borders"):
        # Shift amount if caller wrote `deal sell 11 horses 70` (item_type is actually amount!)
        if raw_k != "resource" and item_type is not None and amount is None and str(item_type).isdigit():
            amount = item_type
            item_type = None
        kind, item_type = _infer_deal_kind_and_item(kind, item_type)
    else:
        kind = raw_k

    def _build_add_lua(use_amt):
        if kind in ("luxury", "strategic"):
            if not item_type:
                raise ValueError(f"deal sell {pid} {kind} requires <RESOURCE_TYPE>")
            res_name = item_type.upper().strip()
            if not res_name.startswith("RESOURCE_"):
                res_name = "RESOURCE_" + res_name
            dur = 30 if kind == "luxury" else 0
            amt = int(use_amt) if use_amt is not None else (1 if kind == "luxury" else 30)
            crit_lua = ""
            if kind == "strategic" and res_name in ("RESOURCE_OIL", "RESOURCE_NITER", "RESOURCE_ALUMINUM") and not allow_critical:
                crit_lua = f'''
local pr = Players[me]:GetResources()
local curAmt = pr:GetResourceAmount(row.Index) or 0
local capAmt = pr:GetResourceStockpileCap(row.Index) or 0
if not (capAmt > 0 and curAmt >= capAmt - 10 and (curAmt - {amt}) >= 30) then
    print(string.format("ERR:CRITICAL_RESOURCE_GUARD|%s|cur=%d|cap=%d|want=%d (pass --allow-critical to override)", row.ResourceType, curAmt, capAmt, {amt}))
    return
end'''
            return f'''
local row = GameInfo.Resources[{_lua_quote(res_name)}]
if not row then print("ERR:UNKNOWN_RESOURCE|" .. {_lua_quote(res_name)}); return end{crit_lua}
local it = d:AddItemOfType(DealItemTypes.RESOURCES, me)
if not it then print("ERR:FAILED_ADD_RESOURCE_ITEM"); return end
it:SetValueType(row.Index)
it:SetDuration({dur})
local maxA = it:GetMaxAmount() or 0
local wantA = math.min({amt}, maxA)
if wantA <= 0 then
    print(string.format("ERR:AI_STOCKPILE_FULL_OR_ZERO|res=%s|max=%d", row.ResourceType, maxA))
    return
end
it:SetAmount(wantA)'''
        elif kind == "favor":
            amt = int(use_amt) if use_amt is not None else 30
            return f'''
local it = d:AddItemOfType(DealItemTypes.FAVOR, me)
if not it then print("ERR:FAILED_ADD_FAVOR_ITEM"); return end
it:SetDuration(0)
local maxA = it:GetMaxAmount() or 0
local wantA = math.min({amt}, maxA)
if wantA <= 0 then
    print(string.format("ERR:ZERO_TRADEABLE_FAVOR|max=%d", maxA))
    return
end
it:SetAmount(wantA)'''
        else:
            return '''
assert(DealAgreementTypes and DealAgreementTypes.OPEN_BORDERS, "NO_OPEN_BORDERS_ENUM")
local it = d:AddItemOfType(DealItemTypes.AGREEMENTS, me)
assert(it, "FAILED_ADD_OPEN_BORDERS")
it:SetSubType(DealAgreementTypes.OPEN_BORDERS)
it:SetDuration(30)'''

    def _run_equalize_pass(use_amt):
        out0 = _run_lua_lines(
            c,
            f'''
local me = Game.GetLocalPlayer()
local other = {pid}
if Players[me]:GetDiplomacy():IsAtWarWith(other) then print("ERR:AT_WAR_WITH_TARGET"); return end
local oldSid = DiplomacyManager.FindOpenSessionID(me, other)
if oldSid and oldSid >= 0 then DiplomacyManager.CloseSession(oldSid) end
DealManager.ClearWorkingDeal(DealDirection.OUTGOING, me, other)
DiplomacyManager.RequestSession(me, other, "MAKE_DEAL")
local sid = DiplomacyManager.FindOpenSessionID(me, other)
if not (sid and sid >= 0) then print("ERR:FAILED_OPEN_MAKE_DEAL_SESSION"); return end
print("DEAL_SESSION_OPEN|sid=" .. tostring(sid))''',
            sleep_s=0.55,
        )
        if any("ERR:" in l or "LUA_ERR|" in l for l in out0):
            _close_deal_session(c, pid)
            return None

        out1 = _run_lua_lines(
            c,
            f'''
local me = Game.GetLocalPlayer()
local other = {pid}
local sid = DiplomacyManager.FindOpenSessionID(me, other)
if not (sid and sid >= 0) then print("ERR:LOST_MAKE_DEAL_SESSION"); return end
DealManager.ClearWorkingDeal(DealDirection.OUTGOING, me, other)
local d = DealManager.GetWorkingDeal(DealDirection.OUTGOING, me, other)
if not d then print("ERR:NO_OUTGOING_WORKING_DEAL"); return end
{_build_add_lua(use_amt)}
local eq = DealManager.SendWorkingDeal(DealProposalAction.EQUALIZE, me, other)
print("DEAL_EQUALIZE_SENT|" .. tostring(eq) .. "|sid=" .. tostring(sid))''',
            sleep_s=0.0,
        )
        if any("ERR:" in l or "LUA_ERR|" in l for l in out1):
            _close_deal_session(c, pid)
            return None

        time.sleep(1.2)
        inc_out = _run_lua_lines(
            c,
            f'''
local me = Game.GetLocalPlayer()
local other = {pid}
local inc = DealManager.GetWorkingDeal(DealDirection.INCOMING, me, other)
local aiGold, aiGPT, ourBad, aiLumpMax, aiGptMax = 0, 0, false, 0, 0
pcall(function()
    local gi = DealManager.GetPossibleDealItems(other, me, DealItemTypes.GOLD)
    for _, it in ipairs(gi or {{}}) do
        if (it.Duration or 0) == 0 then aiLumpMax = math.max(aiLumpMax, it.MaxAmount or 0)
        else aiGptMax = math.max(aiGptMax, it.MaxAmount or 0) end
    end
end)
local isGift = true
if inc then
    isGift = inc:IsGift() and true or false
    print(string.format("DEAL_INCOMING|count=%d|valid=%s|isGift=%s", inc:GetItemCount(), tostring(inc:Validate()), tostring(isGift)))
    for it in inc:Items() do
        local fp = it:GetFromPlayerID()
        local tp = it:GetType()
        local sub = it:GetSubType()
        local amt = it:GetAmount()
        local dur = it:GetDuration()
        print(string.format("  INC_ITEM|from=P%d|type=%s|sub=%s|amt=%d|dur=%d", fp, tostring(tp), tostring(sub), amt, dur))
        if fp == other and tp == DealItemTypes.GOLD then
            if dur == 0 then aiGold = aiGold + amt else aiGPT = aiGPT + amt end
        elseif fp == me then
            if tp == DealItemTypes.CITIES then ourBad = true end
        end
    end
end
print(string.format("DEAL_QUOTE|aiGold=%d|aiGPT=%d|isGift=%s|ourBad=%s|aiLumpMax=%d|aiGptMax=%d",
    aiGold, aiGPT, tostring(isGift), tostring(ourBad), aiLumpMax, aiGptMax))''',
            sleep_s=0.05,
        )
        quote = {"aiGold": 0, "aiGPT": 0, "isGift": True, "ourBad": False, "aiLumpMax": 0, "aiGptMax": 0}
        for l in inc_out:
            if l.startswith("DEAL_QUOTE|"):
                for kv in l.split("|")[1:]:
                    if "=" in kv:
                        k, v = kv.split("=", 1)
                        if k in ("aiGold", "aiGPT", "aiLumpMax", "aiGptMax"):
                            quote[k] = int(v)
                        else:
                            quote[k] = (v == "true")
        return quote

    eff_amt = int(amount) if amount is not None else (1 if kind == "luxury" else (30 if kind in ("strategic", "favor") else 1))
    quote = _run_equalize_pass(eff_amt)
    if quote is None:
        return None

    # Auto-chunk Favor (20) if AI returned 0 on a large Favor ask (>20)
    if kind == "favor" and quote["aiGold"] == 0 and quote["aiGPT"] == 0 and eff_amt > 20:
        print(f"DEAL_RETRY_FAVOR_CHUNK|from={eff_amt}|to=20")
        _close_deal_session(c, pid)
        eff_amt = 20
        quote = _run_equalize_pass(eff_amt)
        if quote is None:
            return None

    # Optional --lump-only fallback: if AI offered GPT only but has lump gold, propose explicit lump conversion
    if lump_only and quote["aiGold"] < int(min_val) and quote["aiGPT"] > 0 and quote["aiLumpMax"] >= int(min_val):
        want_lump = min(quote["aiLumpMax"], max(int(min_val), quote["aiGPT"] * 20))
        _run_lua_lines(
            c,
            f'''
local me = Game.GetLocalPlayer()
local other = {pid}
DealManager.ClearWorkingDeal(DealDirection.OUTGOING, me, other)
local d = DealManager.GetWorkingDeal(DealDirection.OUTGOING, me, other)
if d then
    {_build_add_lua(eff_amt)}
    local gIt = d:AddItemOfType(DealItemTypes.GOLD, other)
    if gIt then
        gIt:SetDuration(0)
        gIt:SetAmount(math.min({want_lump}, gIt:GetMaxAmount() or 0))
        DealManager.SendWorkingDeal(DealProposalAction.EQUALIZE, me, other)
        print("DEAL_LUMP_FALLBACK_SENT|wantLump=" .. tostring({want_lump}))
    end
end''',
            sleep_s=1.2,
        )
        inc2 = _run_lua_lines(
            c,
            f'''
local me, other = Game.GetLocalPlayer(), {pid}
local inc = DealManager.GetWorkingDeal(DealDirection.INCOMING, me, other)
local aiGold, aiGPT, isGift = 0, 0, true
if inc then
    isGift = inc:IsGift() and true or false
    for it in inc:Items() do
        if it:GetFromPlayerID() == other and it:GetType() == DealItemTypes.GOLD then
            if it:GetDuration() == 0 then aiGold = aiGold + it:GetAmount() else aiGPT = aiGPT + it:GetAmount() end
        end
    end
end
print(string.format("DEAL_QUOTE|aiGold=%d|aiGPT=%d|isGift=%s|ourBad=false|aiLumpMax=0|aiGptMax=0", aiGold, aiGPT, tostring(isGift)))''',
            sleep_s=0.05,
        )
        for l in inc2:
            if l.startswith("DEAL_QUOTE|"):
                for kv in l.split("|")[1:]:
                    if "=" in kv:
                        k, v = kv.split("=", 1)
                        if k in ("aiGold", "aiGPT"):
                            quote[k] = int(v)
                        elif k == "isGift":
                            quote[k] = (v == "true")

    ai_gold, ai_gpt = quote["aiGold"], quote["aiGPT"]
    if lump_only:
        score_val = ai_gold
    elif gpt_only:
        score_val = 30 * ai_gpt
    else:
        score_val = ai_gold + 30 * ai_gpt

    if dry_run:
        print(f"OK:DEAL_DRY_RUN|P{pid}|kind={kind}|item={item_type}|amt={eff_amt}|aiGold={ai_gold}|aiGPT={ai_gpt}|scoreVal={score_val}")
        _close_deal_session(c, pid)
        return {"pid": pid, "aiGold": ai_gold, "aiGPT": ai_gpt, "scoreVal": score_val, "amt": eff_amt}

    if (not quote["isGift"]) and (not quote["ourBad"]) and score_val >= int(min_val) and (ai_gold > 0 or ai_gpt > 0):
        _run_lua_lines(
            c,
            f'''
local me, other = Game.GetLocalPlayer(), {pid}
local gBefore = Players[me]:GetTreasury():GetGoldBalance()
local gptBefore = Players[me]:GetTreasury():GetGoldYield() - Players[me]:GetTreasury():GetTotalMaintenance()
DealManager.CopyIncomingToOutgoingWorkingDeal(me, other)
local out = DealManager.GetWorkingDeal(DealDirection.OUTGOING, me, other)
assert(out and (not out:IsGift()), "OUTGOING_GIFT_BLOCKED")
local acc = DealManager.SendWorkingDeal(DealProposalAction.ACCEPTED, me, other)
print(string.format("OK:DEAL_ACCEPTED|ret=%s|aiGold=%d|aiGPT=%d|goldBefore=%.1f|gptBefore=%.1f",
    tostring(acc), {ai_gold}, {ai_gpt}, gBefore, gptBefore))''',
            sleep_s=0.8,
        )
    else:
        print(
            f"ERR:DEAL_NO_VALUE|P{pid}|aiGold={ai_gold}|aiGPT={ai_gpt}|scoreVal={score_val}|minVal={int(min_val)}|ourBad={quote['ourBad']}"
        )

    _close_deal_session(c, pid)
    _run_lua_lines(
        c,
        '''
local me = Game.GetLocalPlayer()
local t = Players[me]:GetTreasury()
print(string.format("DEAL_AFTER|Gold=%.1f|GPT=%.1f", t:GetGoldBalance(), t:GetGoldYield() - t:GetTotalMaintenance()))''',
        sleep_s=0.05,
    )
    return _finish_mutation(c, close_ui=True, skip_diplomacy=True, no_snap=no_snap)


def deal_buy(c, pid, kind, item_type, amount=None, max_gold=400, max_gpt=20, dry_run=False, no_snap=False):
    pid = int(pid)
    raw_k = str(kind).lower().strip()
    if raw_k not in ("luxury", "strategic"):
        if raw_k != "resource" and item_type is not None and amount is None and str(item_type).isdigit():
            amount = item_type
            item_type = None
        kind, item_type = _infer_deal_kind_and_item(kind, item_type)
    else:
        kind = raw_k
    res_name = str(item_type).upper().strip()
    if not res_name.startswith("RESOURCE_"):
        res_name = "RESOURCE_" + res_name
    dur = 30 if kind == "luxury" else 0
    amt = int(amount) if amount is not None else (1 if kind == "luxury" else 20)

    out0 = _run_lua_lines(
        c,
        f'''
local me, other = Game.GetLocalPlayer(), {pid}
if Players[me]:GetDiplomacy():IsAtWarWith(other) then print("ERR:AT_WAR_WITH_TARGET"); return end
local oldSid = DiplomacyManager.FindOpenSessionID(me, other)
if oldSid and oldSid >= 0 then DiplomacyManager.CloseSession(oldSid) end
DealManager.ClearWorkingDeal(DealDirection.OUTGOING, me, other)
DiplomacyManager.RequestSession(me, other, "MAKE_DEAL")
local sid = DiplomacyManager.FindOpenSessionID(me, other)
if not (sid and sid >= 0) then print("ERR:FAILED_OPEN_MAKE_DEAL_SESSION"); return end
print("DEAL_BUY_OPEN|sid=" .. tostring(sid))''',
        sleep_s=0.55,
    )
    if any("ERR:" in l or "LUA_ERR|" in l for l in out0):
        _close_deal_session(c, pid)
        return None

    out1 = _run_lua_lines(
        c,
        f'''
local me, other = Game.GetLocalPlayer(), {pid}
local row = GameInfo.Resources[{_lua_quote(res_name)}]
if not row then print("ERR:UNKNOWN_RESOURCE|" .. {_lua_quote(res_name)}); return end
DealManager.ClearWorkingDeal(DealDirection.OUTGOING, me, other)
local d = DealManager.GetWorkingDeal(DealDirection.OUTGOING, me, other)
if not d then print("ERR:NO_OUTGOING_WORKING_DEAL"); return end
local it = d:AddItemOfType(DealItemTypes.RESOURCES, other)
if not it then print("ERR:FAILED_ADD_AI_RESOURCE"); return end
it:SetValueType(row.Index)
it:SetDuration({dur})
local maxA = it:GetMaxAmount() or 0
local wantA = math.min({amt}, maxA)
if wantA <= 0 then print("ERR:AI_HAS_ZERO_FOR_SALE|" .. row.ResourceType .. "|max=" .. tostring(maxA)); return end
it:SetAmount(wantA)
local eq = DealManager.SendWorkingDeal(DealProposalAction.EQUALIZE, me, other)
print(string.format("DEAL_BUY_EQ_SENT|ret=%s|res=%s|amt=%d", tostring(eq), row.ResourceType, wantA))''',
        sleep_s=0.0,
    )
    if any("ERR:" in l or "LUA_ERR|" in l for l in out1):
        _close_deal_session(c, pid)
        return None

    time.sleep(1.2)
    dry_flag = "true" if dry_run else "false"
    _run_lua_lines(
        c,
        f'''
local me, other = Game.GetLocalPlayer(), {pid}
local maxGold, maxGPT, dryRun = {int(max_gold)}, {int(max_gpt)}, {dry_flag}
local inc = DealManager.GetWorkingDeal(DealDirection.INCOMING, me, other)
local ourGold, ourGPT, ourBad, gotRes = 0, 0, false, false
if inc then
    for it in inc:Items() do
        local fp, tp, amt, dur = it:GetFromPlayerID(), it:GetType(), it:GetAmount(), it:GetDuration()
        print(string.format("  BUY_INC|from=P%d|type=%s|amt=%d|dur=%d", fp, tostring(tp), amt, dur))
        if fp == other and tp == DealItemTypes.RESOURCES then
            gotRes = true
        elseif fp == me and tp == DealItemTypes.GOLD then
            if dur == 0 then ourGold = ourGold + amt else ourGPT = ourGPT + amt end
        elseif fp == me then
            ourBad = true
        end
    end
end
print(string.format("DEAL_BUY_SUMMARY|gotRes=%s|ourGold=%d|ourGPT=%d|ourBad=%s", tostring(gotRes), ourGold, ourGPT, tostring(ourBad)))
if dryRun then
    print("OK:DEAL_BUY_DRY_RUN")
elseif inc and gotRes and (not ourBad) and ourGold <= maxGold and ourGPT <= maxGPT then
    DealManager.CopyIncomingToOutgoingWorkingDeal(me, other)
    local acc = DealManager.SendWorkingDeal(DealProposalAction.ACCEPTED, me, other)
    print(string.format("OK:DEAL_BUY_ACCEPTED|ret=%s|ourGold=%d|ourGPT=%d", tostring(acc), ourGold, ourGPT))
else
    print(string.format("ERR:DEAL_BUY_GUARD_REJECTED|ourGold=%d/%d|ourGPT=%d/%d|ourBad=%s", ourGold, maxGold, ourGPT, maxGPT, tostring(ourBad)))
end''',
        sleep_s=0.6,
    )
    _close_deal_session(c, pid)
    return _finish_mutation(c, close_ui=True, skip_diplomacy=True, no_snap=no_snap)


def deal_best(c, kind, item_type=None, amount=None, lump_only=False, gpt_only=False, min_val=50, allow_critical=False, dry_run=False, no_snap=False):
    raw_k = str(kind).lower().strip()
    if raw_k not in ("luxury", "strategic", "favor", "open_borders"):
        if raw_k != "resource" and item_type is not None and amount is None and str(item_type).isdigit():
            amount = item_type
            item_type = None
        kind, item_type = _infer_deal_kind_and_item(kind, item_type)
    else:
        kind = raw_k

    # Discover candidate non-war met majors
    out = c.write_game(
        '''
local me = Game.GetLocalPlayer()
local dip = Players[me]:GetDiplomacy()
for i = 0, 62 do
    if i ~= me and Players[i] and Players[i]:IsAlive() and Players[i]:IsMajor() and dip:HasMet(i) and (not dip:IsAtWarWith(i)) then
        local ot = Players[i]:GetTreasury()
        local g = ot:GetGoldBalance()
        local gpt = ot:GetGoldYield() - ot:GetTotalMaintenance()
        if g >= 20 or gpt >= 2 then
            print(string.format("CAND|%d|%.0f|%.0f", i, g, gpt))
        end
    end
end''',
        timeout=6.0,
    )
    cands = []
    for l in out:
        if l.startswith("CAND|"):
            p_arr = l.split("|")
            cands.append((int(p_arr[1]), float(p_arr[2]) + 30.0 * max(0.0, float(p_arr[3]))))
    cands.sort(key=lambda x: x[1], reverse=True)
    if not cands:
        print("ERR:DEAL_BEST_NO_BUYERS")
        return None

    best_q = None
    for pid, _ in cands[:6]:
        q = deal_sell(
            c, pid, kind, item_type, amount,
            lump_only=lump_only, gpt_only=gpt_only, min_val=min_val,
            allow_critical=allow_critical, dry_run=True, no_snap=True,
        )
        if q and q["scoreVal"] >= int(min_val):
            if best_q is None or q["scoreVal"] > best_q["scoreVal"]:
                best_q = q

    if not best_q:
        print(f"ERR:DEAL_BEST_NO_VALID_QUOTE|kind={kind}|item={item_type}|minVal={min_val}")
        return None

    print(
        f"DEAL_BEST_WINNER|P{best_q['pid']}|aiGold={best_q['aiGold']}|aiGPT={best_q['aiGPT']}|scoreVal={best_q['scoreVal']}"
    )
    if dry_run:
        return best_q
    return deal_sell(
        c, best_q["pid"], kind, item_type, best_q["amt"],
        lump_only=lump_only, gpt_only=gpt_only, min_val=min_val,
        allow_critical=allow_critical, dry_run=False, no_snap=no_snap,
    )


def deal_peace(c, pid, max_gold=150, max_gpt=10, dry_run=False, no_snap=False):
    pid = int(pid)
    # Step 0: Open empty MAKE_DEAL session and let DiplomacyDealView OnShowHandler complete cleanly
    out0 = _run_lua_lines(
        c,
        f'''
local me = Game.GetLocalPlayer()
local other = {pid}
assert(Players[me]:GetDiplomacy():IsAtWarWith(other), "NOT_AT_WAR_WITH_TARGET")
local oldSid = DiplomacyManager.FindOpenSessionID(me, other)
if oldSid and oldSid >= 0 then DiplomacyManager.CloseSession(oldSid) end
DealManager.ClearWorkingDeal(DealDirection.OUTGOING, me, other)
DiplomacyManager.RequestSession(me, other, "MAKE_DEAL")
local sid = DiplomacyManager.FindOpenSessionID(me, other)
assert(sid and sid >= 0, "FAILED_OPEN_MAKE_DEAL_SESSION")
print("PEACE_SESSION_OPEN|sid=" .. tostring(sid))''',
        sleep_s=0.6,
    )
    if any("LUA_ERR|" in l for l in out0):
        _run_lua_lines(
            c,
            f"DealManager.ClearWorkingDeal(DealDirection.OUTGOING, 0, {pid}); local s=DiplomacyManager.FindOpenSessionID(0,{pid}); if s and s>=0 then DiplomacyManager.CloseSession(s) end",
            sleep_s=0.1,
        )
        print("ERR:PEACE_STEP0_FAILED")
        return None

    # Step A: Clear outgoing, add locked MAKE_PEACE agreement, validate & send EQUALIZE
    out1 = _run_lua_lines(
        c,
        f'''
local me = Game.GetLocalPlayer()
local other = {pid}
local sid = DiplomacyManager.FindOpenSessionID(me, other)
assert(sid and sid >= 0, "LOST_MAKE_DEAL_SESSION")
DealManager.ClearWorkingDeal(DealDirection.OUTGOING, me, other)
local d = DealManager.GetWorkingDeal(DealDirection.OUTGOING, me, other)
assert(d, "NO_OUTGOING_WORKING_DEAL")
assert(DealAgreementTypes and DealAgreementTypes.MAKE_PEACE, "NO_MAKE_PEACE_ENUM")
local it = d:AddItemOfType(DealItemTypes.AGREEMENTS, me)
assert(it, "FAILED_ADD_MAKE_PEACE")
it:SetSubType(DealAgreementTypes.MAKE_PEACE)
it:SetLocked(true)
local val = d:Validate()
local eq = DealManager.SendWorkingDeal(DealProposalAction.EQUALIZE, me, other)
print("PEACE_EQUALIZE_SENT|eq=" .. tostring(eq) .. "|val=" .. tostring(val) .. "|sid=" .. tostring(sid))''',
        sleep_s=0.0,
    )
    if any("LUA_ERR|" in l for l in out1):
        _run_lua_lines(
            c,
            f"DealManager.ClearWorkingDeal(DealDirection.OUTGOING, 0, {pid}); local s=DiplomacyManager.FindOpenSessionID(0,{pid}); if s and s>=0 then DiplomacyManager.CloseSession(s) end",
            sleep_s=0.1,
        )
        print("ERR:PEACE_STEP1_FAILED")
        return None

    # Step B: Wait for AI incoming peace counter-offer
    time.sleep(1.2)

    # Step C: Inspect INCOMING, enforce anti-concession guard, and accept only if safe & not dry_run
    dry_flag = "true" if dry_run else "false"
    _run_lua_lines(
        c,
        f'''
local me = Game.GetLocalPlayer()
local other = {pid}
local maxGold = {int(max_gold)}
local maxGPT = {int(max_gpt)}
local dryRun = {dry_flag}
local inc = DealManager.GetWorkingDeal(DealDirection.INCOMING, me, other)
local hasPeace, ourCities, ourBad = false, false, false
local ourGold, ourGPT, aiGold, aiGPT = 0, 0, 0, 0
if inc then
    for it in inc:Items() do
        local fp = it:GetFromPlayerID()
        local tp = it:GetType()
        local sub = it:GetSubType()
        local amt = it:GetAmount()
        local dur = it:GetDuration()
        print(string.format("PEACE_INC_ITEM|from=P%d|type=%s|sub=%s|amt=%d|dur=%d", fp, tostring(tp), tostring(sub), amt, dur))
        if tp == DealItemTypes.AGREEMENTS and sub == DealAgreementTypes.MAKE_PEACE then
            hasPeace = true
        elseif tp == DealItemTypes.GOLD then
            if fp == me then
                if dur == 0 then ourGold = ourGold + amt else ourGPT = ourGPT + amt end
            elseif fp == other then
                if dur == 0 then aiGold = aiGold + amt else aiGPT = aiGPT + amt end
            end
        elseif fp == me then
            if tp == DealItemTypes.CITIES then
                ourCities = true
            else
                ourBad = true
            end
        end
    end
end
print(string.format("PEACE_SUMMARY|hasPeace=%s|ourCities=%s|ourBad=%s|ourGold=%d|ourGPT=%d|aiGold=%d|aiGPT=%d",
    tostring(hasPeace), tostring(ourCities), tostring(ourBad), ourGold, ourGPT, aiGold, aiGPT))
if dryRun then
    DealManager.ClearWorkingDeal(DealDirection.OUTGOING, me, other)
    local sid = DiplomacyManager.FindOpenSessionID(me, other)
    if sid and sid >= 0 then DiplomacyManager.CloseSession(sid) end
    print("OK:PEACE_DRY_RUN")
elseif inc and hasPeace and (not ourCities) and (not ourBad) and ourGold <= maxGold and ourGPT <= maxGPT then
    DealManager.CopyIncomingToOutgoingWorkingDeal(me, other)
    local acc = DealManager.SendWorkingDeal(DealProposalAction.ACCEPTED, me, other)
    print("PEACE_ACCEPT_SENT|ret=" .. tostring(acc))
else
    DealManager.ClearWorkingDeal(DealDirection.OUTGOING, me, other)
    local sid = DiplomacyManager.FindOpenSessionID(me, other)
    if sid and sid >= 0 then DiplomacyManager.CloseSession(sid) end
    print(string.format("ERR:PEACE_GUARD_REJECTED|maxGold=%d|maxGPT=%d", maxGold, maxGPT))
end''',
        sleep_s=0.6,
    )
    if not dry_run:
        _run_lua_lines(
            c,
            f'''
local me = Game.GetLocalPlayer()
local other = {pid}
local sid = DiplomacyManager.FindOpenSessionID(me, other)
if sid and sid >= 0 then DiplomacyManager.CloseSession(sid) end
local atWar = Players[me]:GetDiplomacy():IsAtWarWith(other)
if not atWar then
    print("OK:PEACE_ACCEPTED|atWar=false|P" .. tostring(other))
else
    print("PEACE_CHECK|atWar=true|P" .. tostring(other))
end''',
            sleep_s=0.1,
        )
    return _finish_mutation(c, close_ui=True, skip_diplomacy=True, no_snap=no_snap)


def send_delegation(c, target_id, no_snap=False):
    pid = int(target_id)
    _run_lua_lines(
        c,
        f'''
local me = Game.GetLocalPlayer()
local target = {pid}
local dip = Players[me]:GetDiplomacy()
if dip:HasDelegationAt(target) then
    print("OK:DELEGATION_ALREADY_ACTIVE|P" .. tostring(target))
    return
end
local oldSid = DiplomacyManager.FindOpenSessionID(me, target)
if oldSid and oldSid >= 0 then DiplomacyManager.CloseSession(oldSid) end
DiplomacyManager.RequestSession(me, target, "DIPLOMATIC_DELEGATION")
print("DELEGATION_REQUESTED|P" .. tostring(target))''',
        sleep_s=0.6,
    )
    _run_lua_lines(
        c,
        f'''
local me = Game.GetLocalPlayer()
local target = {pid}
local sid = DiplomacyManager.FindOpenSessionID(me, target)
if sid and sid >= 0 then
    pcall(function() DiplomacyManager.AddResponse(sid, me, "POSITIVE") end)
    pcall(function() DiplomacyManager.AddResponse(sid, me, "POSITIVE") end)
    DiplomacyManager.CloseSession(sid)
end
local dip = Players[me]:GetDiplomacy()
local hasDel = dip:HasDelegationAt(target)
local stIdx = Players[target]:GetDiplomaticAI():GetDiplomaticStateIndex(me)
local stName = GameInfo.DiplomaticStates[stIdx] and GameInfo.DiplomaticStates[stIdx].StateType or tostring(stIdx)
if hasDel then
    print("OK:DELEGATION_SENT|P" .. tostring(target) .. "|state=" .. stName)
else
    print("ERR:DELEGATION_FAILED|P" .. tostring(target) .. "|state=" .. stName)
end''',
        sleep_s=0.1,
    )
    return _finish_mutation(c, no_snap=no_snap)


def diplo_cmd(c, target_id, action, no_snap=False):
    pid = int(target_id)
    act_key = action.lower().strip()
    if act_key == "peace":
        return deal_peace(c, pid, no_snap=no_snap)
    stmt_map = {
        "war": "DECLARE_SURPRISE_WAR",
        "surprise_war": "DECLARE_SURPRISE_WAR",
        "formal_war": "DECLARE_FORMAL_WAR",
        "friend": "DECLARE_FRIEND",
        "denounce": "DENOUNCE",
        "open_borders": "OPEN_BORDERS",
    }
    if act_key not in stmt_map:
        raise ValueError(f"Unknown diplo action '{action}'. Use: {', '.join(stmt_map)}, peace")
    stmt = stmt_map[act_key]
    _run_lua_lines(
        c,
        f'''
local me = Game.GetLocalPlayer()
local target = {pid}
local oldSid = DiplomacyManager.FindOpenSessionID(me, target)
if oldSid and oldSid >= 0 then DiplomacyManager.CloseSession(oldSid) end
local sid = DiplomacyManager.RequestSession(me, target, {_lua_quote(stmt)})
print("DIPLO_SESSION|" .. {_lua_quote(stmt)} .. "|sid=" .. tostring(sid))''',
        sleep_s=0.6,
    )
    _run_lua_lines(
        c,
        f'''
local me = Game.GetLocalPlayer()
local target = {pid}
local sid = DiplomacyManager.FindOpenSessionID(me, target)
if sid and sid >= 0 then
    pcall(function() DiplomacyManager.AddResponse(sid, me, "POSITIVE") end)
    DiplomacyManager.CloseSession(sid)
end
local dip = Players[me]:GetDiplomacy()
local isFriend = false
pcall(function() isFriend = (dip.HasDeclaredFriendship and dip:HasDeclaredFriendship(target)) or (Players[target]:GetDiplomaticAI():GetDiplomaticStateIndex(me) == GameInfo.DiplomaticStates["DIPLO_STATE_DECLARED_FRIEND"].Index) end)
print(string.format("OK:DIPLO_CHECK|P%d|war=%s|friend=%s", target, tostring(dip:IsAtWarWith(target)), tostring(isFriend)))''',
        sleep_s=0.1,
    )
    return _finish_mutation(c, no_snap=no_snap)


def policy_cmd(c, mode, items, no_snap=False):
    mode = mode.lower().strip()
    if mode == "unlock":
        _run_lua_lines(
            c,
            '''
local me = Game.GetLocalPlayer()
local cul = Players[me]:GetCulture()
local cost = cul:GetCostToUnlockPolicies() or 0
if cost <= 0 then
    print("OK:POLICIES_ALREADY_UNLOCKED")
    return
end
UI.RequestPlayerOperation(me, PlayerOperations.UNLOCK_POLICIES, {})
print("POLICIES_UNLOCK_SENT|cost=" .. tostring(cost))''',
            sleep_s=0.5,
        )
        _run_lua_lines(
            c,
            '''
local cost = Players[Game.GetLocalPlayer()]:GetCulture():GetCostToUnlockPolicies() or -1
print("OK:POLICIES_UNLOCK_AFTER|cost=" .. tostring(cost))''',
            sleep_s=0.1,
        )
        return _finish_mutation(c, no_snap=no_snap)

    if mode == "fill":
        if not items:
            raise ValueError("Usage: turn_helper.py policy fill <POLICY_TYPE> [...]")
        pol_list = [p.upper().strip() for p in items]
        pol_lua = ", ".join(_lua_quote(p) for p in pol_list)
        out1 = _run_lua_lines(
            c,
            f'''
local cul = Players[Game.GetLocalPlayer()]:GetCulture()
local wantPols = {{ {pol_lua} }}
local usedSlots, clearList, addList = {{}}, {{}}, {{}}
for _, pname in ipairs(wantPols) do
    local row = GameInfo.Policies[pname]
    if not row then print("ERR:UNKNOWN_POLICY|" .. pname); return end
    local picked = -1
    -- Pass 1: exact empty slot type; Pass 2: empty wildcard
    for pass = 1, 2 do
        for i = 0, cul:GetNumPolicySlots() - 1 do
            if not usedSlots[i] and cul:GetSlotPolicy(i) == -1 then
                local sRow = GameInfo.GovernmentSlots[cul:GetSlotType(i)]
                local sType = sRow and sRow.GovernmentSlotType or ""
                if (pass == 1 and sType == row.GovernmentSlotType) or (pass == 2 and sType == "SLOT_WILDCARD") then
                    picked = i
                    break
                end
            end
        end
        if picked >= 0 then break end
    end
    if picked < 0 then print("ERR:NO_COMPATIBLE_EMPTY_SLOT|" .. row.PolicyType); return end
    usedSlots[picked] = true
    table.insert(clearList, picked)
    addList[picked] = row.Index
    print("POLICY_FILL_PLAN|slot=" .. tostring(picked) .. "|pol=" .. row.PolicyType .. "|idx=" .. tostring(row.Index))
end
cul:RequestPolicyChanges(clearList, addList)''',
            sleep_s=0.5,
        )
        if not any("ERR:" in l or "LUA_ERR|" in l for l in out1):
            _run_lua_lines(
                c,
                '''
local cul = Players[Game.GetLocalPlayer()]:GetCulture()
for i = 0, cul:GetNumPolicySlots() - 1 do
    local pidx = cul:GetSlotPolicy(i)
    local pn = (pidx and pidx >= 0 and GameInfo.Policies[pidx]) and GameInfo.Policies[pidx].PolicyType or "EMPTY"
    print("OK:POLICY_SLOT|" .. i .. "=" .. pn)
end''',
                sleep_s=0.05,
            )
        return _finish_mutation(c, no_snap=no_snap)

    if mode == "set":
        if not items:
            raise ValueError("Usage: turn_helper.py policy set <POLICY_A> <POLICY_B> ... OR <slot>:<POLICY> ...")
        has_colon = any(":" in entry for entry in items)
        if has_colon:
            pairs = []
            for entry in items:
                if ":" not in entry:
                    raise ValueError(f"Mix of slotted and slotless policy args not allowed: {entry}")
                slot_s, pol_s = entry.split(":", 1)
                pairs.append((int(slot_s), pol_s.upper().strip()))
            plan_lua = "\n".join(
                f'''
do
    local row = GameInfo.Policies[{_lua_quote(pol)}]
    if not row then print("ERR:UNKNOWN_POLICY|" .. {_lua_quote(pol)}); return end
    local sType = GameInfo.GovernmentSlots[cul:GetSlotType({slot})].GovernmentSlotType
    if not (sType == "SLOT_WILDCARD" or sType == row.GovernmentSlotType) then
        print("ERR:SLOT_MISMATCH|slot={slot}|slotType=" .. tostring(sType) .. "|polType=" .. tostring(row.GovernmentSlotType))
        return
    end
    table.insert(clearList, {slot})
    addList[{slot}] = row.Index
    expected[{slot}] = row.Index
end'''
                for slot, pol in pairs
            )
        else:
            pol_lua = ", ".join(_lua_quote(p.upper().strip()) for p in items)
            plan_lua = f'''
local wantPols = {{ {pol_lua} }}
local nSlots = cul:GetNumPolicySlots()
local slotTypes = {{}}
for i = 0, nSlots - 1 do
    local sr = GameInfo.GovernmentSlots[cul:GetSlotType(i)]
    slotTypes[i] = sr and sr.GovernmentSlotType or ""
end
local assigned = {{}}
local unmatched = {{}}
for _, pname in ipairs(wantPols) do
    local row = GameInfo.Policies[pname]
    if not row then print("ERR:UNKNOWN_POLICY|" .. pname); return end
    local placed = false
    for i = 0, nSlots - 1 do
        if assigned[i] == nil and slotTypes[i] == row.GovernmentSlotType then
            assigned[i] = row
            placed = true
            break
        end
    end
    if not placed then table.insert(unmatched, row) end
end
for _, row in ipairs(unmatched) do
    local placed = false
    for i = 0, nSlots - 1 do
        if assigned[i] == nil and slotTypes[i] == "SLOT_WILDCARD" then
            assigned[i] = row
            placed = true
            break
        end
    end
    if not placed then
        print("ERR:NO_SLOT_FOR_POLICY|" .. row.PolicyType .. "|need=" .. tostring(row.GovernmentSlotType))
        return
    end
end
for i = 0, nSlots - 1 do
    if assigned[i] then
        table.insert(clearList, i)
        addList[i] = assigned[i].Index
        expected[i] = assigned[i].Index
    end
end'''
        out1 = _run_lua_lines(
            c,
            f'''
local cul = Players[Game.GetLocalPlayer()]:GetCulture()
local unlockCost = 0
pcall(function() unlockCost = cul:GetCostToUnlockPolicies() or 0 end)
local hasEmpty = false
for i = 0, cul:GetNumPolicySlots() - 1 do if cul:GetSlotPolicy(i) == -1 then hasEmpty = true end end
if unlockCost > 0 and not hasEmpty then
    print("ERR:POLICIES_LOCKED|unlock_cost=" .. tostring(unlockCost) .. " (run `policy unlock` or wait for civic completion)")
    return
end
local clearList, addList, expected = {{}}, {{}}, {{}}
{plan_lua}
cul:RequestPolicyChanges(clearList, addList)
local expParts = {{}}
for sl, idx in pairs(expected) do table.insert(expParts, tostring(sl) .. ":" .. tostring(idx)) end
print("POLICY_SENT|" .. table.concat(expParts, ","))''',
            sleep_s=0.55,
        )
        if any("ERR:" in l or "LUA_ERR|" in l for l in out1):
            return _finish_mutation(c, no_snap=no_snap)
        expected_pairs = []
        for l in out1:
            if l.startswith("POLICY_SENT|"):
                for kv in l.split("|", 1)[1].split(","):
                    if ":" in kv:
                        s_i, p_i = kv.split(":", 1)
                        expected_pairs.append((int(s_i), int(p_i)))
        chk_lua = "\n".join(
            f'''
do
    local got = cul:GetSlotPolicy({sl})
    if got == {want} then print("OK:POLICY_SET|slot={sl}|idx=" .. tostring(got))
    else print("ERR:POLICY_REJECTED|slot={sl}|got=" .. tostring(got) .. "|want={want}") end
end'''
            for sl, want in expected_pairs
        )
        _run_lua_lines(
            c,
            f"local cul = Players[Game.GetLocalPlayer()]:GetCulture()\n{chk_lua}",
            sleep_s=0.05,
        )
        return _finish_mutation(c, no_snap=no_snap)

    raise ValueError("Usage: turn_helper.py policy fill|set|unlock ...")


def gov_cmd(c, gov_type, no_snap=False):
    gt = gov_type.upper().strip()
    _run_lua_lines(
        c,
        f'''
local cul = Players[Game.GetLocalPlayer()]:GetCulture()
local row = GameInfo.Governments[{_lua_quote(gt)}]
assert(row, "UNKNOWN_GOV:" .. {_lua_quote(gt)})
cul:RequestChangeGovernment(row.Hash)''',
        sleep_s=0.6,
    )
    _run_lua_lines(
        c,
        f'''
local cul = Players[Game.GetLocalPlayer()]:GetCulture()
local curIdx = cul:GetCurrentGovernment()
local curRow = curIdx and curIdx >= 0 and GameInfo.Governments[curIdx] or nil
local curName = curRow and curRow.GovernmentType or "NONE"
if curName == {_lua_quote(gt)} then
    print("OK:GOV_CHANGED|" .. curName .. "|slots=" .. tostring(cul:GetNumPolicySlots()))
else
    print("ERR:GOV_CHANGE_FAILED|got=" .. curName .. "|want=" .. {_lua_quote(gt)})
end''',
        sleep_s=0.1,
    )
    return _finish_mutation(c, no_snap=no_snap)


def move_cmd(c, uid, x, y, attack=False, no_snap=False):
    uid, x, y = int(uid), int(x), int(y)
    atk_lua = (
        "tp[UnitOperationTypes.PARAM_MODIFIERS] = UnitOperationMoveModifiers.ATTACK + UnitOperationMoveModifiers.MOVE_IGNORE_UNEXPLORED_DESTINATION"
        if attack
        else ""
    )
    out1 = _run_lua_lines(
        c,
        f'''
local me = Game.GetLocalPlayer()
local p = Players[me]
local u = p:GetUnits():FindID({uid})
assert(u, "UNIT_NOT_FOUND:{uid}")
local ui = GameInfo.Units[u:GetType()]
local plot = Map.GetPlot({x}, {y})
assert(plot, "BAD_PLOT:({x},{y})")
local sb = GameInfo.Technologies["TECH_SHIPBUILDING"]
local sail = GameInfo.Technologies["TECH_SAILING"]
local can_embark = (sb and p:GetTechs():HasTech(sb.Index)) or (ui.UnitType == "UNIT_BUILDER" and sail and p:GetTechs():HasTech(sail.Index))
if plot:IsWater() and ui.Domain == "DOMAIN_LAND" and not can_embark then
    print("ERR:WATER_NO_SHIPBUILDING|({x},{y})")
    return
end
local oldX, oldY, oldMv = u:GetX(), u:GetY(), u:GetMovesRemaining()
local tp = {{ [UnitOperationTypes.PARAM_X] = {x}, [UnitOperationTypes.PARAM_Y] = {y} }}
{atk_lua}
if not UnitManager.CanStartOperation(u, UnitOperationTypes.MOVE_TO, nil, tp) then
    print(string.format("ERR:CANNOT_MOVE|uid=%d|from=(%d,%d)|to=(%d,%d)|mv=%.1f", {uid}, oldX, oldY, {x}, {y}, oldMv))
    return
end
UnitManager.RequestOperation(u, UnitOperationTypes.MOVE_TO, tp)
print(string.format("MOVE_SENT|uid=%d|from=(%d,%d)|to=(%d,%d)|oldMv=%.1f", {uid}, oldX, oldY, {x}, {y}, oldMv))''',
        sleep_s=0.6,
    )
    if not any("ERR:" in l or "LUA_ERR|" in l for l in out1):
        _run_lua_lines(
            c,
            f'''
local u = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
if not u then
    print("OK:UNIT_CONSUMED_OR_GONE|uid={uid}")
else
    print(string.format("MOVE_AFTER|uid={uid}|now=(%d,%d)|mv=%.1f|hp=%d", u:GetX(), u:GetY(), u:GetMovesRemaining(), u:GetMaxDamage()-u:GetDamage()))
end''',
            sleep_s=0.1,
        )
    return _finish_mutation(c, no_snap=no_snap)


def ranged_cmd(c, uid, x, y, no_snap=False):
    uid, x, y = int(uid), int(x), int(y)
    out1 = _run_lua_lines(
        c,
        f'''
local u = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
assert(u, "UNIT_NOT_FOUND:{uid}")
local plot = Map.GetPlot({x}, {y})
assert(plot, "BAD_PLOT:({x},{y})")
local tp = {{ [UnitOperationTypes.PARAM_X] = {x}, [UnitOperationTypes.PARAM_Y] = {y} }}
if not UnitManager.CanStartOperation(u, UnitOperationTypes.RANGE_ATTACK, nil, tp) then
    print("ERR:CANNOT_RANGE_ATTACK|uid={uid}|target=({x},{y})")
    return
end
UnitManager.RequestOperation(u, UnitOperationTypes.RANGE_ATTACK, tp)''',
        sleep_s=0.6,
    )
    if not any("ERR:" in l or "LUA_ERR|" in l for l in out1):
        _run_lua_lines(
            c,
            f'''
local u = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
if u then
    print(string.format("OK:RANGED_AFTER|uid={uid}|mv=%.1f", u:GetMovesRemaining()))
end''',
            sleep_s=0.1,
        )
    return _finish_mutation(c, no_snap=no_snap)


def citystrike_cmd(c, cid, x, y, no_snap=False):
    cid, x, y = int(cid), int(x), int(y)
    _run_lua_lines(
        c,
        f'''
local city = Players[Game.GetLocalPlayer()]:GetCities():FindID({cid})
assert(city, "CITY_NOT_FOUND:{cid}")
local tp = {{ [CityCommandTypes.PARAM_X] = {x}, [CityCommandTypes.PARAM_Y] = {y} }}
if not CityManager.CanStartCommand(city, CityCommandTypes.RANGE_ATTACK, tp) then
    print("ERR:CANNOT_CITY_STRIKE|cid={cid}|target=({x},{y})")
    return
end
CityManager.RequestCommand(city, CityCommandTypes.RANGE_ATTACK, tp)
print("OK:CITY_STRIKE_SENT|cid={cid}|target=({x},{y})")''',
        sleep_s=0.6,
    )
    return _finish_mutation(c, no_snap=no_snap)


def air_targets(c, uid):
    uid = int(uid)
    _run_lua_lines(
        c,
        f'''
local u = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
assert(u, "UNIT_NOT_FOUND:{uid}")
local ui = GameInfo.Units[u:GetType()]
print(string.format("AIR_UNIT|uid=%d|%s|pos=(%d,%d)|mv=%.1f/%.1f|range=%d",
    {uid}, ui and ui.UnitType or "?", u:GetX(), u:GetY(), u:GetMovesRemaining(), u:GetMaxMoves(), ui and (ui.Range or 0) or 0))
for _, entry in ipairs({{ {{"REBASE", UnitOperationTypes.REBASE}}, {{"AIR_ATTACK", UnitOperationTypes.AIR_ATTACK}}, {{"DEPLOY", UnitOperationTypes.DEPLOY}} }}) do
    local lbl, op = entry[1], entry[2]
    local coords = {{}}
    pcall(function()
        local res = UnitManager.GetOperationTargets(u, op)
        if res and UnitOperationResults and res[UnitOperationResults.PLOTS] then
            for _, pidx in ipairs(res[UnitOperationResults.PLOTS]) do
                local pt = Map.GetPlotByIndex(pidx)
                if pt then table.insert(coords, string.format("(%d,%d)", pt:GetX(), pt:GetY())) end
            end
        end
    end)
    print("  AIR_" .. lbl .. "_TARGETS|" .. tostring(#coords) .. "|" .. table.concat(coords, ","))
end''',
        sleep_s=0.1,
    )


def air_cmd(c, mode, uid, x=None, y=None, no_snap=False):
    # Support both `air <mode> <uid> [x y]` and `air <uid> <mode> [x y]`
    if str(mode).isdigit() and not str(uid).isdigit():
        mode, uid = uid, mode
    mode = str(mode).lower().strip()
    if mode == "targets":
        return air_targets(c, uid)
    op_map = {"attack": "AIR_ATTACK", "rebase": "REBASE", "deploy": "DEPLOY"}
    if mode not in op_map or x is None or y is None:
        raise ValueError("Usage: turn_helper.py air <targets <uid> | <attack|rebase|deploy> <uid> <x> <y>>")
    op_name = op_map[mode]
    uid, x, y = int(uid), int(x), int(y)
    out1 = _run_lua_lines(
        c,
        f'''
local u = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
assert(u, "UNIT_NOT_FOUND:{uid}")
local tp = {{ [UnitOperationTypes.PARAM_X] = {x}, [UnitOperationTypes.PARAM_Y] = {y} }}
local op = UnitOperationTypes.{op_name}
local bCan, tRes = UnitManager.CanStartOperation(u, op, nil, tp, true)
if not bCan then
    local pl = Map.GetPlot({x}, {y})
    local pil = pl and pl:IsImprovementPillaged() or false
    local impI = pl and pl:GetImprovementType() or -1
    local impN = (impI and impI >= 0 and GameInfo.Improvements[impI]) and GameInfo.Improvements[impI].ImprovementType or "NONE"
    local tgts = {{}}
    pcall(function()
        local tr = UnitManager.GetOperationTargets(u, op)
        if tr and UnitOperationResults and tr[UnitOperationResults.PLOTS] then
            for i, pidx in ipairs(tr[UnitOperationResults.PLOTS]) do
                if i <= 12 then
                    local pt = Map.GetPlotByIndex(pidx)
                    if pt then table.insert(tgts, string.format("(%d,%d)", pt:GetX(), pt:GetY())) end
                end
            end
        end
    end)
    print(string.format("ERR:CANNOT_{op_name}|uid={uid}|pos=(%d,%d)|target=({x},{y})|dist=%d|imp=%s|pil=%s|valid=%s",
        u:GetX(), u:GetY(), Map.GetPlotDistance(u:GetX(), u:GetY(), {x}, {y}), impN, tostring(pil), table.concat(tgts, ",")))
    return
end
UnitManager.RequestOperation(u, op, tp)''',
        sleep_s=0.6,
    )
    if not any("ERR:" in l or "LUA_ERR|" in l for l in out1):
        _run_lua_lines(
            c,
            f'''
local u = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
if u then
    print(string.format("OK:{op_name}_AFTER|uid={uid}|pos=(%d,%d)|mv=%.1f", u:GetX(), u:GetY(), u:GetMovesRemaining()))
end''',
            sleep_s=0.1,
        )
    return _finish_mutation(c, no_snap=no_snap)


def unit_cmd(c, uid, action, arg=None, confirm=False, no_snap=False):
    uid = int(uid)
    act = action.lower().strip()
    if act == "promote":
        if not arg:
            _run_lua_lines(
                c,
                f'''
local u = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
assert(u, "UNIT_NOT_FOUND:{uid}")
local ui = GameInfo.Units[u:GetType()]
local opts = {{}}
if ui and ui.PromotionClass and ui.PromotionClass ~= "" then
    for pr in GameInfo.UnitPromotions() do
        if pr.PromotionClass == ui.PromotionClass then
            local tp = {{ [UnitCommandTypes.PARAM_PROMOTION_TYPE] = pr.Index }}
            if UnitManager.CanStartCommand(u, UnitCommandTypes.PROMOTE, tp) then
                table.insert(opts, pr)
            end
        end
    end
end
print("CAN_PROMOTE=" .. tostring(#opts > 0))
for _, r in ipairs(opts) do
    print("  PROMO_OPT|" .. r.UnitPromotionType .. "|idx=" .. tostring(r.Index))
end''',
                sleep_s=0.1,
            )
            return None
        pr = arg.upper().strip()
        lua = f'''
local u = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
assert(u, "UNIT_NOT_FOUND:{uid}")
local row = GameInfo.UnitPromotions[{_lua_quote(pr)}]
assert(row and type(row.Index) == "number", "UNKNOWN_PROMO:" .. {_lua_quote(pr)})
local tp = {{ [UnitCommandTypes.PARAM_PROMOTION_TYPE] = row.Index }}
assert(UnitManager.CanStartCommand(u, UnitCommandTypes.PROMOTE, tp), "CANNOT_PROMOTE:{pr}")
UnitManager.RequestCommand(u, UnitCommandTypes.PROMOTE, tp)
print("OK:UNIT_PROMOTED|uid={uid}|promo=" .. row.UnitPromotionType)'''
    elif act == "upgrade":
        lua = f'''
local me = Game.GetLocalPlayer()
local p = Players[me]
local u = p:GetUnits():FindID({uid})
assert(u, "UNIT_NOT_FOUND:{uid}")
local cost = 0
pcall(function() cost = u:GetUpgradeCost() or 0 end)
local bCan, tRes = UnitManager.CanStartCommand(u, UnitCommandTypes.UPGRADE, false, true)
if not bCan then
    local pl = Map.GetPlot(u:GetX(), u:GetY())
    local own = pl and pl:GetOwner() or -1
    local reasons = {{}}
    if tRes and UnitCommandResults and tRes[UnitCommandResults.FAILURE_REASONS] then
        for _, r in ipairs(tRes[UnitCommandResults.FAILURE_REASONS]) do table.insert(reasons, tostring(Locale.Lookup(r))) end
    elseif tRes and UnitOperationResults and tRes[UnitOperationResults.FAILURE_REASONS] then
        for _, r in ipairs(tRes[UnitOperationResults.FAILURE_REASONS]) do table.insert(reasons, tostring(Locale.Lookup(r))) end
    end
    print(string.format("ERR:CANNOT_UPGRADE|uid={uid}|cost=%d|gold=%.1f|mv=%.1f|tileOwner=P%d|reasons=%s",
        cost, p:GetTreasury():GetGoldBalance(), u:GetMovesRemaining(), own, table.concat(reasons, "; ")))
    return
end
UnitManager.RequestCommand(u, UnitCommandTypes.UPGRADE)
print("OK:UNIT_UPGRADED|uid={uid}|cost=" .. tostring(cost))'''
    elif act == "activate_gp":
        lua = f'''
local u = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
assert(u, "UNIT_NOT_FOUND:{uid}")
local cmd = GameInfo.UnitCommands.UNITCOMMAND_ACTIVATE_GREAT_PERSON.Hash
assert(UnitManager.CanStartCommand(u, cmd), "CANNOT_ACTIVATE_GP|uid={uid}")
UnitManager.RequestCommand(u, cmd)
print("OK:GP_ACTIVATED|uid={uid}")'''
    elif act in ("corps", "army"):
        cname = "FORM_CORPS" if act == "corps" else "FORM_ARMY"
        partner_id = int(arg) if (arg is not None and str(arg).isdigit()) else -1
        out1 = _run_lua_lines(
            c,
            f'''
local me = Game.GetLocalPlayer()
local p = Players[me]
local u = p:GetUnits():FindID({uid})
assert(u, "UNIT_NOT_FOUND:{uid}")
local cmd = UnitCommandTypes.{cname}
local tRes = UnitManager.GetCommandTargets(u, cmd)
local tUnits = (tRes and UnitCommandResults and tRes[UnitCommandResults.UNITS]) or {{}}
local wantPartner = {partner_id}
local partner = nil
for _, uc in ipairs(tUnits) do
    local cand = p:GetUnits():FindID(uc.id)
    if cand and (wantPartner < 0 or cand:GetID() == wantPartner) then
        partner = cand
        break
    end
end
if not partner then
    local avail = {{}}
    for _, uc in ipairs(tUnits) do table.insert(avail, tostring(uc.id)) end
    print(string.format("ERR:CANNOT_{cname}|uid={uid}|pos=(%d,%d)|wantPartner=%d|validPartners=%s",
        u:GetX(), u:GetY(), wantPartner, table.concat(avail, ",")))
    return
end
local tp = {{
    [UnitCommandTypes.PARAM_UNIT_PLAYER] = partner:GetOwner(),
    [UnitCommandTypes.PARAM_UNIT_ID] = partner:GetID(),
}}
if not UnitManager.CanStartCommand(u, cmd, tp) then
    print(string.format("ERR:CANNOT_{cname}_PAIR|uid={uid}|partner=%d", partner:GetID()))
    return
end
UnitManager.RequestCommand(u, cmd, tp)
print(string.format("{cname}_SENT|uid={uid}|partner=%d", partner:GetID()))''',
            sleep_s=0.6,
        )
        if not any("ERR:" in l or "LUA_ERR|" in l for l in out1):
            _run_lua_lines(
                c,
                f'''
local u = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
if u then
    local mf = u.GetMilitaryFormation and u:GetMilitaryFormation() or 0
    local fmt = (mf == 2) and "ARMY" or ((mf == 1) and "CORPS" or "STANDARD")
    print("OK:{cname}_AFTER|uid={uid}|formation=" .. fmt .. "|mv=" .. tostring(u:GetMovesRemaining()))
else
    print("OK:{cname}_MERGED_INTO_PARTNER|uid={uid}")
end''',
                sleep_s=0.1,
            )
        return _finish_mutation(c, no_snap=no_snap)
    elif act in ("disperse", "raid"):
        cmd_key = "UNITCOMMAND_TREAT_WITH_CLAN_DISPERSE" if act == "disperse" else "UNITCOMMAND_TREAT_WITH_CLAN_RAID"
        lua = f'''
local u = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
assert(u, "UNIT_NOT_FOUND:{uid}")
local cRow = GameInfo.UnitCommands[{_lua_quote(cmd_key)}]
assert(cRow, "UNKNOWN_UNIT_COMMAND:{cmd_key}")
if not UnitManager.CanStartCommand(u, cRow.Hash) then
    print("ERR:CANNOT_{act.upper()}|uid={uid}|pos=(" .. u:GetX() .. "," .. u:GetY() .. ") (requires melee/cavalry adjacent or on camp)")
    return
end
UnitManager.RequestCommand(u, cRow.Hash)
print("OK:{cmd_key}|uid={uid}")'''
    elif act == "delete":
        if not confirm:
            raise ValueError("Refused deleting unit without --confirm flag!")
        lua = f'''
local u = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
assert(u, "UNIT_NOT_FOUND:{uid}")
assert(UnitManager.CanStartCommand(u, UnitCommandTypes.DELETE), "CANNOT_DELETE|uid={uid}")
UnitManager.RequestCommand(u, UnitCommandTypes.DELETE)
print("OK:UNIT_DELETED|uid={uid}")'''
    elif act in ("improve", "industry", "corporation", "fort", "trap", "barricade"):
        if act == "improve":
            if not arg:
                raise ValueError("Usage: turn_helper.py unitcmd <uid> improve <IMPROVEMENT_TYPE>")
            imp = arg.upper().strip()
            if not imp.startswith("IMPROVEMENT_"):
                imp = "IMPROVEMENT_" + imp
            imp_select_lua = f"local row = GameInfo.Improvements[{_lua_quote(imp)}]"
        elif act == "industry":
            imp_select_lua = 'local row = GameInfo.Improvements["IMPROVEMENT_INDUSTRY"]'
        elif act == "corporation":
            imp_select_lua = 'local row = GameInfo.Improvements["IMPROVEMENT_CORPORATION"]'
        elif act == "fort":
            imp_select_lua = 'local row = GameInfo.Improvements["IMPROVEMENT_FORT"]'
        elif act == "trap":
            imp_select_lua = '''
local ui = GameInfo.Units[u:GetType()]
local wantImp = (ui and ui.UnitType == "UNIT_MILITARY_ENGINEER") and "IMPROVEMENT_MODERN_TRAP_DEFENSE" or "IMPROVEMENT_ANCIENT_TRAP_DEFENSE"
local row = GameInfo.Improvements[wantImp]'''
        else:
            imp_select_lua = '''
local ui = GameInfo.Units[u:GetType()]
local wantImp = (ui and ui.UnitType == "UNIT_MILITARY_ENGINEER") and "IMPROVEMENT_MODERN_TOWER_DEFENSE" or "IMPROVEMENT_ANCIENT_TOWER_DEFENSE"
local row = GameInfo.Improvements[wantImp]'''
        lua = f'''
local u = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
assert(u, "UNIT_NOT_FOUND:{uid}")
{imp_select_lua}
assert(row, "UNKNOWN_IMPROVEMENT:{act}")
local ux, uy = u:GetX(), u:GetY()
local pl = Map.GetPlot(ux, uy)
if pl and pl:IsNaturalWonder() then
    print(string.format("ERR:NATURAL_WONDER_NOT_IMPROVABLE|uid={uid}|pos=(%d,%d)|imp=%s", ux, uy, row.ImprovementType))
    return
end
local tp = {{
    [UnitOperationTypes.PARAM_X] = ux,
    [UnitOperationTypes.PARAM_Y] = uy,
    [UnitOperationTypes.PARAM_IMPROVEMENT_TYPE] = row.Hash,
}}
local bCan, tRes = UnitManager.CanStartOperation(u, UnitOperationTypes.BUILD_IMPROVEMENT, nil, tp, true)
if not bCan then
    local reasons = {{}}
    if tRes and UnitOperationResults and tRes[UnitOperationResults.FAILURE_REASONS] then
        for _, r in ipairs(tRes[UnitOperationResults.FAILURE_REASONS]) do table.insert(reasons, tostring(Locale.Lookup(r))) end
    end
    print(string.format("ERR:CANNOT_IMPROVE|uid={uid}|pos=(%d,%d)|imp=%s|reasons=%s", ux, uy, row.ImprovementType, table.concat(reasons, "; ")))
    return
end
UnitManager.RequestOperation(u, UnitOperationTypes.BUILD_IMPROVEMENT, tp)
print("OK:IMPROVED|uid={uid}|imp=" .. row.ImprovementType)'''
    elif act in ("park", "excavate"):
        op_key = "UNITOPERATION_DESIGNATE_PARK" if act == "park" else "UNITOPERATION_EXCAVATE"
        lua = f'''
local u = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
assert(u, "UNIT_NOT_FOUND:{uid}")
local opRow = GameInfo.UnitOperations[{_lua_quote(op_key)}]
assert(opRow, "UNKNOWN_OP:{op_key}")
local tp = {{ [UnitOperationTypes.PARAM_X] = u:GetX(), [UnitOperationTypes.PARAM_Y] = u:GetY() }}
if not UnitManager.CanStartOperation(u, opRow.Hash, nil, tp) then
    print(string.format("ERR:CANNOT_{act.upper()}|uid={uid}|pos=(%d,%d)", u:GetX(), u:GetY()))
    return
end
UnitManager.RequestOperation(u, opRow.Hash, tp)
print("OK:{op_key}|uid={uid}")'''
    else:
        omap = {
            "pillage": "PILLAGE",
            "chop": "REMOVE_FEATURE",
            "harvest": "HARVEST_RESOURCE",
            "repair": "REPAIR",
            "remove_imp": "REMOVE_IMPROVEMENT",
            "found": "FOUND_CITY",
            "fortify": "FORTIFY",
            "heal": "REST_REPAIR",
            "sleep": "SLEEP",
        }
        if act not in omap:
            raise ValueError(f"Unknown unitcmd '{action}'")
        oname = omap[act]
        lua = f'''
local u = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
assert(u, "UNIT_NOT_FOUND:{uid}")
local op = UnitOperationTypes.{oname}
local tp = {{ [UnitOperationTypes.PARAM_X] = u:GetX(), [UnitOperationTypes.PARAM_Y] = u:GetY() }}
local bCan, tRes = UnitManager.CanStartOperation(u, op, nil, tp, true)
if not bCan then
    local reasons = {{}}
    if tRes and UnitOperationResults and tRes[UnitOperationResults.FAILURE_REASONS] then
        for _, r in ipairs(tRes[UnitOperationResults.FAILURE_REASONS]) do table.insert(reasons, tostring(Locale.Lookup(r))) end
    end
    print(string.format("ERR:CANNOT_{oname}|uid={uid}|pos=(%d,%d)|reasons=%s", u:GetX(), u:GetY(), table.concat(reasons, "; ")))
    return
end
UnitManager.RequestOperation(u, op, tp)
print("OK:{oname}|uid={uid}")'''

    _run_lua_lines(c, lua, sleep_s=0.55)
    return _finish_mutation(c, no_snap=no_snap)


def build_cmd(c, cid, kind, item_type=None, x=None, y=None, no_snap=False):
    cid = int(cid)
    meta_map = {
        "unit": ("Units", "PARAM_UNIT_TYPE"),
        "building": ("Buildings", "PARAM_BUILDING_TYPE"),
        "district": ("Districts", "PARAM_DISTRICT_TYPE"),
        "project": ("Projects", "PARAM_PROJECT_TYPE"),
    }
    k_low = str(kind).lower().strip()
    if k_low not in meta_map:
        # Auto-infer kind from UNIT_/BUILDING_/DISTRICT_/PROJECT_ prefix if caller omitted kind
        cand = str(kind).upper().strip()
        if cand.startswith("UNIT_"):
            inferred = "unit"
        elif cand.startswith("BUILDING_"):
            inferred = "building"
        elif cand.startswith("DISTRICT_"):
            inferred = "district"
        elif cand.startswith("PROJECT_"):
            inferred = "project"
        else:
            raise ValueError("Usage: turn_helper.py build <city_id> [unit|building|district|project] <TYPE> [x y]")
        # Shift positional args (item_type -> x, x -> y)
        y = x
        x = item_type
        item_type = cand
        k_low = inferred
    if not item_type:
        raise ValueError("Usage: turn_helper.py build <city_id> [unit|building|district|project] <TYPE> [x y]")
    tbl, pkey = meta_map[k_low]
    tname = str(item_type).upper().strip()
    xy_lua = (
        f"tp[CityOperationTypes.PARAM_X] = {int(x)}; tp[CityOperationTypes.PARAM_Y] = {int(y)}"
        if (x is not None and y is not None)
        else ""
    )
    out1 = _run_lua_lines(
        c,
        f'''
local city = Players[Game.GetLocalPlayer()]:GetCities():FindID({cid})
assert(city, "CITY_NOT_FOUND:{cid}")
local row = GameInfo.{tbl}[{_lua_quote(tname)}]
if not row then print("ERR:UNKNOWN_ITEM|" .. {_lua_quote(tname)}); return end
local tp = {{
    [CityOperationTypes.{pkey}] = row.Hash,
    [CityOperationTypes.PARAM_INSERT_MODE] = CityOperationTypes.VALUE_EXCLUSIVE,
}}
{xy_lua}
local bCan, tRes = CityManager.CanStartOperation(city, CityOperationTypes.BUILD, tp, true)
if not bCan then
    local reasons = {{}}
    if tRes and CityOperationResults and tRes[CityOperationResults.FAILURE_REASONS] then
        for _, r in ipairs(tRes[CityOperationResults.FAILURE_REASONS]) do
            table.insert(reasons, tostring(Locale.Lookup(r)))
        end
    end
    print("ERR:CANNOT_BUILD|cid={cid}|item=" .. {_lua_quote(tname)} .. "|reasons=" .. table.concat(reasons, "; "))
    return
end
CityManager.RequestOperation(city, CityOperationTypes.BUILD, tp)''',
        sleep_s=0.45,
    )
    if not any("ERR:" in l or "LUA_ERR|" in l for l in out1):
        _run_lua_lines(
            c,
            f'''
local city = Players[Game.GetLocalPlayer()]:GetCities():FindID({cid})
local bq = city:GetBuildQueue()
local cur = "NONE"
pcall(function()
    local h = bq:GetCurrentProductionTypeHash()
    if h and h ~= 0 then
        local r = GameInfo.Units[h] or GameInfo.Buildings[h] or GameInfo.Districts[h] or GameInfo.Projects[h]
        if r then cur = r.UnitType or r.BuildingType or r.DistrictType or r.ProjectType or ("HASH_" .. tostring(h))
        else cur = "HASH_" .. tostring(h) end
    end
end)
print("OK:BUILD_QUEUE|cid={cid}|now=" .. cur .. "|want=" .. {_lua_quote(tname)})''',
            sleep_s=0.1,
        )
    return _finish_mutation(c, no_snap=no_snap)


def purchase_cmd(c, cid, kind, item_type=None, yld="gold", formation="standard", no_snap=False):
    cid = int(cid)
    k_low = str(kind).lower().strip()
    if k_low not in ("unit", "building"):
        cand = str(kind).upper().strip()
        if cand.startswith("UNIT_"):
            inferred = "unit"
        elif cand.startswith("BUILDING_"):
            inferred = "building"
        else:
            raise ValueError("Usage: turn_helper.py purchase <city_id> [unit|building] <TYPE> [gold|faith] [standard|corps|army]")
        formation = yld if yld in ("standard", "corps", "army") else formation
        yld = item_type if item_type else "gold"
        item_type = cand
        k_low = inferred
    if not item_type:
        raise ValueError("Usage: turn_helper.py purchase <city_id> <unit|building> <TYPE> [gold|faith] [standard|corps|army]")
    tbl, pkey = ("Units", "PARAM_UNIT_TYPE") if k_low == "unit" else ("Buildings", "PARAM_BUILDING_TYPE")
    yld_type = "YIELD_FAITH" if "faith" in str(yld).lower().strip() else "YIELD_GOLD"
    fmt_map = {
        "standard": "STANDARD_MILITARY_FORMATION",
        "corps": "CORPS_MILITARY_FORMATION",
        "army": "ARMY_MILITARY_FORMATION",
    }
    fmt_name = fmt_map.get(str(formation).lower().strip(), "STANDARD_MILITARY_FORMATION")
    fmt_lua = (
        f"tp[CityCommandTypes.PARAM_MILITARY_FORMATION_TYPE] = MilitaryFormationTypes.{fmt_name}"
        if k_low == "unit"
        else ""
    )
    _run_lua_lines(
        c,
        f'''
local p = Players[Game.GetLocalPlayer()]
local city = p:GetCities():FindID({cid})
assert(city, "CITY_NOT_FOUND:{cid}")
local row = GameInfo.{tbl}[{_lua_quote(str(item_type).upper().strip())}]
if not row then print("ERR:UNKNOWN_ITEM|" .. {_lua_quote(item_type)}); return end
local yRow = GameInfo.Yields[{_lua_quote(yld_type)}]
local tp = {{
    [CityCommandTypes.{pkey}] = row.Hash,
    [CityCommandTypes.PARAM_YIELD_TYPE] = yRow.Index,
}}
{fmt_lua}
local bCan, tRes = CityManager.CanStartCommand(city, CityCommandTypes.PURCHASE, tp, true)
if not bCan then
    local reasons = {{}}
    if tRes and CityCommandResults and tRes[CityCommandResults.FAILURE_REASONS] then
        for _, r in ipairs(tRes[CityCommandResults.FAILURE_REASONS]) do
            table.insert(reasons, tostring(Locale.Lookup(r)))
        end
    end
    print(string.format("ERR:CANNOT_PURCHASE|cid={cid}|item=%s|yield=%s|gold=%.1f|faith=%.1f|reasons=%s",
        {_lua_quote(item_type)}, {_lua_quote(yld_type)}, p:GetTreasury():GetGoldBalance(), p:GetReligion():GetFaithBalance(), table.concat(reasons, "; ")))
    return
end
local beforeG = p:GetTreasury():GetGoldBalance()
local beforeF = p:GetReligion():GetFaithBalance()
CityManager.RequestCommand(city, CityCommandTypes.PURCHASE, tp)
print(string.format("OK:PURCHASE_SENT|item=%s|yield=%s|goldBefore=%.1f|faithBefore=%.1f", {_lua_quote(item_type)}, {_lua_quote(yld_type)}, beforeG, beforeF))''',
        sleep_s=0.5,
    )
    return _finish_mutation(c, no_snap=no_snap)


def buyplot_cmd(c, cid, x, y, no_snap=False):
    cid, x, y = int(cid), int(x), int(y)
    out1 = _run_lua_lines(
        c,
        f'''
local p = Players[Game.GetLocalPlayer()]
local city = p:GetCities():FindID({cid})
assert(city, "CITY_NOT_FOUND:{cid}")
local pl = Map.GetPlot({x}, {y})
assert(pl, "BAD_PLOT:({x},{y})")
if pl:GetOwner() == Game.GetLocalPlayer() then
    print("OK:PLOT_ALREADY_OWNED|({x},{y})")
    return
end
local cost = 0
pcall(function() cost = city:GetGold():GetPlotPurchaseCost(pl:GetIndex()) or 0 end)
local gold = p:GetTreasury():GetGoldBalance()
if cost > 0 and gold < cost then
    print(string.format("ERR:CANNOT_BUY_PLOT_GOLD|cid={cid}|({x},{y})|cost=%d|gold=%.1f", cost, gold))
    return
end
local chosenTp = nil
for _, cand in ipairs({{EventSubTypes and EventSubTypes.PLOT, 1, 0, true}}) do
    if cand ~= nil then
        local tp = {{
            [CityCommandTypes.PARAM_PLOT_PURCHASE] = cand,
            [CityCommandTypes.PARAM_X] = {x},
            [CityCommandTypes.PARAM_Y] = {y},
        }}
        if CityManager.CanStartCommand(city, CityCommandTypes.PURCHASE, tp) then
            chosenTp = tp
            break
        end
    end
end
if not chosenTp then
    local tpNoParam = {{ [CityCommandTypes.PARAM_X] = {x}, [CityCommandTypes.PARAM_Y] = {y} }}
    if CityManager.CanStartCommand(city, CityCommandTypes.PURCHASE, tpNoParam) then chosenTp = tpNoParam end
end
if not chosenTp then
    print(string.format("ERR:CANNOT_BUY_PLOT|cid={cid}|({x},{y})|cost=%d|gold=%.1f|dist=%d",
        cost, gold, Map.GetPlotDistance(city:GetX(), city:GetY(), {x}, {y})))
    return
end
CityManager.RequestCommand(city, CityCommandTypes.PURCHASE, chosenTp)''',
        sleep_s=0.45,
    )
    if not any("ERR:" in l or "LUA_ERR|" in l or "OK:PLOT_ALREADY_OWNED" in l for l in out1):
        _run_lua_lines(
            c,
            f'''
local pl = Map.GetPlot({x}, {y})
local own = pl and pl:GetOwner() or -1
if own == Game.GetLocalPlayer() then
    print("OK:PLOT_BOUGHT|({x},{y})|owner=" .. tostring(own))
else
    print("ERR:PLOT_NOT_OWNED|({x},{y})|owner=" .. tostring(own))
end''',
            sleep_s=0.1,
        )
    return _finish_mutation(c, no_snap=no_snap)


def keepcity_cmd(c, directive="keep", no_snap=False):
    dmap = {
        "keep": "KEEP",
        "raze": "RAZE",
        "liberate": "LIBERATE_FOUNDER",
        "liberate_prev": "LIBERATE_PREVIOUS_OWNER",
    }
    dk = directive.lower().strip()
    if dk not in dmap:
        raise ValueError("Usage: turn_helper.py keepcity [keep|raze|liberate|liberate_prev]")
    dconst = dmap[dk]
    _run_lua_lines(
        c,
        f'''
local p = Players[Game.GetLocalPlayer()]
local nc = p:GetCities():GetNextCapturedCity()
if not nc then
    print("OK:NO_CAPTURED_CITY_PENDING")
    return
end
local cid = nc:GetID()
local cname = Locale.Lookup(nc:GetName())
local tp = {{ [UnitOperationTypes.PARAM_FLAGS] = CityDestroyDirectives.{dconst} }}
assert(CityManager.CanStartCommand(nc, CityCommandTypes.DESTROY, tp), "CANNOT_DESTROY_DIRECTIVE:{dconst}")
CityManager.RequestCommand(nc, CityCommandTypes.DESTROY, tp)
print("OK:CITY_DECISION|{dconst}|id=" .. tostring(cid) .. "|" .. tostring(cname))''',
        sleep_s=0.55,
    )
    if dconst == "KEEP":
        _run_lua_lines(
            c,
            '''
local p = Players[Game.GetLocalPlayer()]
for _, city in p:GetCities():Members() do
    local ci = city:GetCulturalIdentity()
    if ci then
        local lpt = ci:GetLoyaltyPerTurn() or 0
        if lpt < 0 or (ci:GetLoyalty() or 100) < 90 then
            print(string.format("CITY_LOYALTY_CHECK|id=%d|%s|loy=%.1f|lpt=%.1f|flipT=%d%s",
                city:GetID(), Locale.Lookup(city:GetName()), ci:GetLoyalty() or 0, lpt, ci:GetTurnsToConversion() or 0,
                lpt < 0 and "|WARN:ASSIGN_VICTOR_AND_GARRISON" or ""))
        end
    end
end''',
            sleep_s=0.05,
        )
    return _finish_mutation(c, no_snap=no_snap)


def research_cmd(c, tech_type, no_snap=False):
    tt = tech_type.upper().strip()
    _run_lua_lines(
        c,
        f'''
local p = Players[Game.GetLocalPlayer()]
local row = GameInfo.Technologies[{_lua_quote(tt)}]
assert(row, "UNKNOWN_TECH:" .. {_lua_quote(tt)})
UI.RequestPlayerOperation(Game.GetLocalPlayer(), PlayerOperations.RESEARCH, {{
    [PlayerOperations.PARAM_TECH_TYPE] = p:GetTechs():GetResearchPath(row.Hash),
    [PlayerOperations.PARAM_INSERT_MODE] = PlayerOperations.VALUE_EXCLUSIVE,
}})''',
        sleep_s=0.3,
    )
    return _finish_mutation(c, no_snap=no_snap)


def civic_cmd(c, civic_type, no_snap=False):
    ct = civic_type.upper().strip()
    _run_lua_lines(
        c,
        f'''
local p = Players[Game.GetLocalPlayer()]
local row = GameInfo.Civics[{_lua_quote(ct)}]
assert(row, "UNKNOWN_CIVIC:" .. {_lua_quote(ct)})
UI.RequestPlayerOperation(Game.GetLocalPlayer(), PlayerOperations.PROGRESS_CIVIC, {{
    [PlayerOperations.PARAM_CIVIC_TYPE] = p:GetCulture():GetCivicPath(row.Hash),
    [PlayerOperations.PARAM_INSERT_MODE] = PlayerOperations.VALUE_EXCLUSIVE,
}})''',
        sleep_s=0.3,
    )
    return _finish_mutation(c, no_snap=no_snap)


def envoy_cmd(c, cs_pid, count=1, no_snap=False):
    cs_pid, count = int(cs_pid), int(count)
    _run_lua_lines(
        c,
        f'''
local me = Game.GetLocalPlayer()
for _i = 1, {count} do
    UI.RequestPlayerOperation(me, PlayerOperations.GIVE_INFLUENCE_TOKEN, {{
        [PlayerOperations.PARAM_PLAYER_ONE] = {cs_pid}
    }})
end
print("OK:ENVOYS_SENT|cs=P{cs_pid}|count={count}")''',
        sleep_s=0.45,
    )
    return _finish_mutation(c, no_snap=no_snap)


def levy_cmd(c, cs_pid, no_snap=False):
    cs_pid = int(cs_pid)
    _run_lua_lines(
        c,
        f'''
UI.RequestPlayerOperation(Game.GetLocalPlayer(), PlayerOperations.LEVY_MILITARY, {{
    [PlayerOperations.PARAM_PLAYER_ONE] = {cs_pid}
}})
print("OK:LEVY_SENT|cs=P{cs_pid}")''',
        sleep_s=0.5,
    )
    return _finish_mutation(c, no_snap=no_snap)


def gp_cmd(c, action, ind_type, currency=None, no_snap=False):
    act = action.lower().strip()
    if act not in ("recruit", "reject", "patronize"):
        raise ValueError("Usage: turn_helper.py gp <recruit|reject|patronize> <CLASS_OR_INDIVIDUAL> [faith|gold]")
    if act == "patronize":
        cur_arg = (currency or "faith").lower().strip()
        if cur_arg not in ("faith", "gold"):
            raise ValueError("Usage: turn_helper.py gp patronize <CLASS_OR_INDIVIDUAL> <faith|gold>")
        lua_yield = "YieldTypes.FAITH" if cur_arg == "faith" else "YieldTypes.GOLD"
        op = "PATRONIZE_GREAT_PERSON"
    else:
        lua_yield = None
        op = "RECRUIT_GREAT_PERSON" if act == "recruit" else "REJECT_GREAT_PERSON"

    raw_it = ind_type.upper().strip()
    cls_aliases = {
        "ENGINEER", "SCIENTIST", "MERCHANT", "GENERAL",
        "ADMIRAL", "WRITER", "ARTIST", "MUSICIAN", "PROPHET",
    }
    if raw_it in cls_aliases or raw_it.startswith("GREAT_PERSON_CLASS_"):
        cls_name = raw_it if raw_it.startswith("GREAT_PERSON_CLASS_") else ("GREAT_PERSON_CLASS_" + raw_it)
        if act == "patronize":
            _run_lua_lines(
                c,
                f'''
local me = Game.GetLocalPlayer()
local gp = Game.GetGreatPeople()
local chosen = nil
for _, entry in ipairs(gp:GetTimeline() or {{}}) do
    local cr = entry.Class and GameInfo.GreatPersonClasses[entry.Class] or nil
    if cr and cr.GreatPersonClassType == {_lua_quote(cls_name)} and entry.Individual then
        chosen = GameInfo.GreatPersonIndividuals[entry.Individual]
        break
    end
end
if not chosen then print("ERR:NO_ACTIVE_GP_IN_CLASS|" .. {_lua_quote(cls_name)}); return end
local cost = gp:GetPatronizeCost(me, chosen.Index, {lua_yield})
if not gp:CanPatronizePerson(me, chosen.Index, {lua_yield}) then
    print("ERR:CANNOT_PATRONIZE|" .. chosen.GreatPersonIndividualType .. "|yield={cur_arg}|cost=" .. tostring(cost))
    return
end
UI.RequestPlayerOperation(me, PlayerOperations.PATRONIZE_GREAT_PERSON, {{
    [PlayerOperations.PARAM_GREAT_PERSON_INDIVIDUAL_TYPE] = chosen.Index,
    [PlayerOperations.PARAM_YIELD_TYPE] = {lua_yield}
}})
print("OK:PATRONIZE_GREAT_PERSON|" .. chosen.GreatPersonIndividualType .. "|yield={cur_arg}|cost=" .. tostring(cost) .. "|idx=" .. tostring(chosen.Index))''',
                sleep_s=0.6,
            )
            return _finish_mutation(c, no_snap=no_snap)
        _run_lua_lines(
            c,
            f'''
local me = Game.GetLocalPlayer()
local gp = Game.GetGreatPeople()
local chosen = nil
for _, entry in ipairs(gp:GetTimeline() or {{}}) do
    local cr = entry.Class and GameInfo.GreatPersonClasses[entry.Class] or nil
    if cr and cr.GreatPersonClassType == {_lua_quote(cls_name)} and entry.Individual then
        chosen = GameInfo.GreatPersonIndividuals[entry.Individual]
        break
    end
end
if not chosen then print("ERR:NO_ACTIVE_GP_IN_CLASS|" .. {_lua_quote(cls_name)}); return end
UI.RequestPlayerOperation(me, PlayerOperations.{op}, {{
    [PlayerOperations.PARAM_GREAT_PERSON_INDIVIDUAL_TYPE] = chosen.Index
}})
print("OK:{op}|" .. chosen.GreatPersonIndividualType .. "|idx=" .. tostring(chosen.Index))''',
            sleep_s=0.5,
        )
        return _finish_mutation(c, no_snap=no_snap)

    it = raw_it if raw_it.startswith("GREAT_PERSON_INDIVIDUAL_") else ("GREAT_PERSON_INDIVIDUAL_" + raw_it)
    if act == "patronize":
        _run_lua_lines(
            c,
            f'''
local me = Game.GetLocalPlayer()
local gp = Game.GetGreatPeople()
local row = GameInfo.GreatPersonIndividuals[{_lua_quote(it)}]
assert(row and type(row.Index) == "number", "UNKNOWN_GP:" .. {_lua_quote(it)})
local cost = gp:GetPatronizeCost(me, row.Index, {lua_yield})
if not gp:CanPatronizePerson(me, row.Index, {lua_yield}) then
    print("ERR:CANNOT_PATRONIZE|" .. row.GreatPersonIndividualType .. "|yield={cur_arg}|cost=" .. tostring(cost))
    return
end
UI.RequestPlayerOperation(me, PlayerOperations.PATRONIZE_GREAT_PERSON, {{
    [PlayerOperations.PARAM_GREAT_PERSON_INDIVIDUAL_TYPE] = row.Index,
    [PlayerOperations.PARAM_YIELD_TYPE] = {lua_yield}
}})
print("OK:PATRONIZE_GREAT_PERSON|" .. row.GreatPersonIndividualType .. "|yield={cur_arg}|cost=" .. tostring(cost) .. "|idx=" .. tostring(row.Index))''',
            sleep_s=0.6,
        )
        return _finish_mutation(c, no_snap=no_snap)
    _run_lua_lines(
        c,
        f'''
local row = GameInfo.GreatPersonIndividuals[{_lua_quote(it)}]
assert(row and type(row.Index) == "number", "UNKNOWN_GP:" .. {_lua_quote(it)})
UI.RequestPlayerOperation(Game.GetLocalPlayer(), PlayerOperations.{op}, {{
    [PlayerOperations.PARAM_GREAT_PERSON_INDIVIDUAL_TYPE] = row.Index
}})
print("OK:{op}|" .. row.GreatPersonIndividualType .. "|idx=" .. tostring(row.Index))''',
        sleep_s=0.5,
    )
    return _finish_mutation(c, no_snap=no_snap)


def commemorate_cmd(c, comm_type, no_snap=False):
    ct = comm_type.upper().strip()
    _run_lua_lines(
        c,
        f'''
local row = GameInfo.CommemorationTypes[{_lua_quote(ct)}]
assert(row and type(row.Index) == "number", "UNKNOWN_COMMEMORATION:" .. {_lua_quote(ct)})
UI.RequestPlayerOperation(Game.GetLocalPlayer(), PlayerOperations.COMMEMORATE, {{
    [PlayerOperations.PARAM_COMMEMORATION_TYPE] = row.Index
}})
print("OK:COMMEMORATED|" .. row.CommemorationType .. "|idx=" .. tostring(row.Index))''',
        sleep_s=0.5,
    )
    return _finish_mutation(c, no_snap=no_snap)


def pantheon_cmd(c, belief_type, no_snap=False):
    bt = belief_type.upper().strip()
    if bt == "LIST":
        _run_lua_lines(
            c,
            '''
local me = Game.GetLocalPlayer()
local gd = Game.GetReligion()
local curP = Players[me]:GetReligion():GetPantheon()
local curName = curP >= 0 and GameInfo.Beliefs[curP].BeliefType or "NONE"
local avail = {}
for row in GameInfo.Beliefs() do
    if row.BeliefClassType == "BELIEF_CLASS_PANTHEON" then
        if not gd:IsInSomePantheon(row.Index) and not gd:IsInSomeReligion(row.Index) then
            table.insert(avail, row.BeliefType)
        end
    end
end
print("OUR_PANTHEON=" .. curName)
print("AVAIL_PANTHEONS=" .. table.concat(avail, ","))''',
            sleep_s=0.1,
        )
        return None
    if not bt.startswith("BELIEF_"):
        bt = "BELIEF_" + bt
    _run_lua_lines(
        c,
        f'''
local me = Game.GetLocalPlayer()
local gd = Game.GetReligion()
local row = GameInfo.Beliefs[{_lua_quote(bt)}]
assert(row, "UNKNOWN_BELIEF:" .. {_lua_quote(bt)})
local curP = Players[me]:GetReligion():GetPantheon()
if curP >= 0 then
    print("OK:PANTHEON_ALREADY_SET|" .. GameInfo.Beliefs[curP].BeliefType)
    return
end
if gd:IsInSomePantheon(row.Index) or gd:IsInSomeReligion(row.Index) then
    local avail = {{}}
    for r in GameInfo.Beliefs() do
        if r.BeliefClassType == "BELIEF_CLASS_PANTHEON" and not gd:IsInSomePantheon(r.Index) and not gd:IsInSomeReligion(r.Index) then
            table.insert(avail, r.BeliefType)
        end
    end
    print("ERR:PANTHEON_ALREADY_TAKEN|" .. row.BeliefType)
    print("AVAIL_PANTHEONS=" .. table.concat(avail, ","))
    return
end
UI.RequestPlayerOperation(me, PlayerOperations.FOUND_PANTHEON, {{
    [PlayerOperations.PARAM_BELIEF_TYPE] = row.Hash,
    [PlayerOperations.PARAM_INSERT_MODE] = PlayerOperations.VALUE_EXCLUSIVE,
}})
print("PANTHEON_SENT|" .. row.BeliefType)''',
        sleep_s=0.6,
    )
    _run_lua_lines(
        c,
        f'''
local me = Game.GetLocalPlayer()
local row = GameInfo.Beliefs[{_lua_quote(bt)}]
local curP = Players[me]:GetReligion():GetPantheon()
local curName = curP >= 0 and GameInfo.Beliefs[curP].BeliefType or "NONE"
if row and curP == row.Index then
    print("OK:PANTHEON_FOUNDED|" .. row.BeliefType)
else
    print("ERR:PANTHEON_FAILED|cur=" .. curName .. "|want=" .. {_lua_quote(bt)})
end''',
        sleep_s=0.1,
    )
    return _finish_mutation(c, no_snap=no_snap)


def traderoute_list(c, uid):
    uid = int(uid)
    _run_lua_lines(
        c,
        f'''
local me = Game.GetLocalPlayer()
local p = Players[me]
local u = p:GetUnits():FindID({uid})
assert(u, "TRADER_NOT_FOUND:{uid}")
local ux, uy = u:GetX(), u:GetY()
local origCity = Cities.GetCityInPlot(ux, uy)
local tm = Game.GetTradeManager()
local dip = p:GetDiplomacy()
local found = 0
for pid = 0, 62 do
    if Players[pid] and Players[pid]:IsAlive() and (pid == me or (dip and dip:HasMet(pid) and not dip:IsAtWarWith(pid))) then
        local civ = tostring(PlayerConfigurations[pid]:GetCivilizationTypeName()):gsub("CIVILIZATION_", "")
        for _, destC in Players[pid]:GetCities():Members() do
            local dx, dy = destC:GetX(), destC:GetY()
            local tp = {{
                [UnitOperationTypes.PARAM_X0] = dx,
                [UnitOperationTypes.PARAM_Y0] = dy,
                [UnitOperationTypes.PARAM_X1] = ux,
                [UnitOperationTypes.PARAM_Y1] = uy,
            }}
            if UnitManager.CanStartOperation(u, UnitOperationTypes.MAKE_TRADE_ROUTE, nil, tp) then
                found = found + 1
                local yStr = ""
                pcall(function()
                    if origCity and tm then
                        local rY = tm:CalculateOriginYieldsFromPotentialRoute(me, origCity:GetID(), pid, destC:GetID()) or {{}}
                        local pY = tm:CalculateOriginYieldsFromPath(me, origCity:GetID(), pid, destC:GetID()) or {{}}
                        local mY = tm:CalculateOriginYieldsFromModifiers(me, origCity:GetID(), pid, destC:GetID()) or {{}}
                        local labels = {{"F", "P", "G", "S", "C", "Fa"}}
                        local buf = {{}}
                        for k = 1, 6 do
                            local v = (rY[k] or 0) + (pY[k] or 0) + (mY[k] or 0)
                            if v > 0 then table.insert(buf, string.format("+%.0f%s", v, labels[k])) end
                        end
                        yStr = table.concat(buf, " ")
                    end
                end)
                print(string.format("TR_OPT|P%d:%s|%s|(%d,%d)|%s",
                    pid, civ, Locale.Lookup(destC:GetName()):gsub("|", "/"), dx, dy, yStr))
            end
        end
    end
end
print("TR_LIST_COUNT=" .. tostring(found))''',
        sleep_s=0.1,
    )


def traderoute_transfer(c, uid, dest_x, dest_y, no_snap=False):
    uid, dest_x, dest_y = int(uid), int(dest_x), int(dest_y)
    _run_lua_lines(
        c,
        f'''
local u = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
assert(u, "TRADER_NOT_FOUND:{uid}")
local tp = {{
    [UnitOperationTypes.PARAM_X] = {dest_x},
    [UnitOperationTypes.PARAM_Y] = {dest_y},
}}
assert(UnitManager.CanStartOperation(u, UnitOperationTypes.TELEPORT_TO_CITY, nil, tp), "CANNOT_TRANSFER_TRADER|dest=({dest_x},{dest_y})")
UnitManager.RequestOperation(u, UnitOperationTypes.TELEPORT_TO_CITY, tp)
print("OK:TRADER_TRANSFERRED|uid={uid}|dest=({dest_x},{dest_y})")''',
        sleep_s=0.4,
    )
    return _finish_mutation(c, no_snap=no_snap)


def traderoute_cmd(c, arg1, arg2=None, arg3=None, arg4=None, no_snap=False):
    if str(arg1).lower() == "list" and arg2 is not None:
        return traderoute_list(c, arg2)
    if arg2 is not None and str(arg2).lower() == "list":
        return traderoute_list(c, arg1)
    if str(arg1).lower() == "transfer" and arg2 is not None and arg3 is not None and arg4 is not None:
        return traderoute_transfer(c, arg2, arg3, arg4, no_snap=no_snap)
    if arg2 is None or arg3 is None:
        raise ValueError("Usage: turn_helper.py traderoute list <uid> | traderoute transfer <uid> <dest_x> <dest_y> | traderoute <uid> <dest_x> <dest_y>")
    uid, dest_x, dest_y = int(arg1), int(arg2), int(arg3)
    _run_lua_lines(
        c,
        f'''
local u = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
assert(u, "TRADER_NOT_FOUND:{uid}")
local tp = {{
    [UnitOperationTypes.PARAM_X0] = {dest_x},
    [UnitOperationTypes.PARAM_Y0] = {dest_y},
    [UnitOperationTypes.PARAM_X1] = u:GetX(),
    [UnitOperationTypes.PARAM_Y1] = u:GetY(),
}}
assert(UnitManager.CanStartOperation(u, UnitOperationTypes.MAKE_TRADE_ROUTE, nil, tp), "CANNOT_MAKE_TRADE_ROUTE|dest=({dest_x},{dest_y})")
UnitManager.RequestOperation(u, UnitOperationTypes.MAKE_TRADE_ROUTE, tp)
print("OK:TRADE_ROUTE_STARTED|uid={uid}|dest=({dest_x},{dest_y})")''',
        sleep_s=0.5,
    )
    return _finish_mutation(c, no_snap=no_snap)


def spy_cmd(c, sub, args, no_snap=False):
    sub = sub.lower().strip()
    if sub == "status":
        _run_lua_lines(
            c,
            '''
local me = Game.GetLocalPlayer()
local p = Players[me]
local dip = p:GetDiplomacy()
local turn = Game.GetCurrentGameTurn()
local cap = (dip and dip.GetSpyCapacity) and (dip:GetSpyCapacity() or 0) or 0
local cnt = 0
for _, u in p:GetUnits():Members() do
    local ui = GameInfo.Units[u:GetType()]
    if ui and ui.UnitType == "UNIT_SPY" then
        cnt = cnt + 1
        local sx, sy = u:GetX(), u:GetY()
        local op = u.GetSpyOperation and u:GetSpyOperation() or -1
        local opName = "IDLE"
        local left = 0
        if op and op >= 0 then
            local r = GameInfo.UnitOperations[op]
            opName = r and r.OperationType or ("OP_" .. tostring(op))
            local endT = u.GetSpyOperationEndTurn and u:GetSpyOperationEndTurn() or turn
            left = math.max(0, endT - turn)
        end
        local pl = Map.GetPlot(sx, sy)
        local own = pl and pl:GetOwner() or -1
        local city = Cities.GetCityInPlot(sx, sy)
        local cName = city and Locale.Lookup(city:GetName()):gsub("|", "/") or "NONE"
        print(string.format("SPY_STATUS|uid=%d|pos=(%d,%d)|owner=P%d|city=%s|mv=%.1f|op=%s|left=%dt",
            u:GetID(), sx, sy, own, cName, u:GetMovesRemaining(), opName, left))
    end
end
print(string.format("SPY_SUMMARY|active=%d|cap=%d", cnt, cap))''',
            sleep_s=0.1,
        )
        return None
    if not args:
        raise ValueError("Usage: turn_helper.py spy <status | list|travel|ops|mission <uid> ...>")
    uid = int(args[0])

    if sub == "list":
        pid_cond = f"(pid == {int(args[1])})" if len(args) > 1 else "true"
        _run_lua_lines(
            c,
            f'''
local me = Game.GetLocalPlayer()
local spy = Players[me]:GetUnits():FindID({uid})
assert(spy, "UNIT_NOT_FOUND:{uid}")
local spIdx = GameInfo.Districts["DISTRICT_SPACEPORT"].Index
local campIdx = GameInfo.Districts["DISTRICT_CAMPUS"].Index
local chIdx = GameInfo.Districts["DISTRICT_COMMERCIAL_HUB"].Index
local izIdx = GameInfo.Districts["DISTRICT_INDUSTRIAL_ZONE"].Index
local dip = Players[me]:GetDiplomacy()
for pid = 0, 62 do
    if pid ~= me and {pid_cond} and Players[pid] and Players[pid]:IsAlive() and Players[pid]:IsMajor() and dip:HasMet(pid) then
        local civ = tostring(PlayerConfigurations[pid]:GetCivilizationTypeName()):gsub("CIVILIZATION_", "")
        for _, city in Players[pid]:GetCities():Members() do
            local cx, cy = city:GetX(), city:GetY()
            local tp = {{ [UnitOperationTypes.PARAM_X] = cx, [UnitOperationTypes.PARAM_Y] = cy }}
            local pl = Map.GetPlot(cx, cy)
            if pl and UnitManager.CanStartOperation(spy, UnitOperationTypes.SPY_TRAVEL_NEW_CITY, pl, tp) then
                local ds = city:GetDistricts()
                print(string.format("SPY_TGT|P%d|%s|%s|(%d,%d)|pop=%d|SP=%s|CAMP=%s|CH=%s|IZ=%s",
                    pid, civ, Locale.Lookup(city:GetName()):gsub("|", "/"), cx, cy, city:GetPopulation(),
                    tostring(ds:HasDistrict(spIdx)), tostring(ds:HasDistrict(campIdx)),
                    tostring(ds:HasDistrict(chIdx)), tostring(ds:HasDistrict(izIdx))))
            end
        end
    end
end''',
            sleep_s=0.1,
        )
        return None

    if sub == "travel":
        if len(args) < 3:
            raise ValueError("Usage: turn_helper.py spy travel <uid> <x> <y>")
        x, y = int(args[1]), int(args[2])
        _run_lua_lines(
            c,
            f'''
local spy = Players[Game.GetLocalPlayer()]:GetUnits():FindID({uid})
assert(spy, "UNIT_NOT_FOUND:{uid}")
local pl = Map.GetPlot({x}, {y})
assert(pl, "BAD_PLOT:({x},{y})")
local tp = {{ [UnitOperationTypes.PARAM_X] = {x}, [UnitOperationTypes.PARAM_Y] = {y} }}
assert(UnitManager.CanStartOperation(spy, UnitOperationTypes.SPY_TRAVEL_NEW_CITY, pl, tp), "CANNOT_SPY_TRAVEL|uid={uid}|dest=({x},{y})")
UnitManager.RequestOperation(spy, UnitOperationTypes.SPY_TRAVEL_NEW_CITY, tp)
print("OK:SPY_TRAVEL_SENT|uid={uid}|dest=({x},{y})")''',
            sleep_s=0.6,
        )
        return _finish_mutation(c, no_snap=no_snap)

    if sub == "ops":
        _run_lua_lines(
            c,
            f'''
local me = Game.GetLocalPlayer()
local spy = Players[me]:GetUnits():FindID({uid})
assert(spy, "UNIT_NOT_FOUND:{uid}")
local sx, sy = spy:GetX(), spy:GetY()
local cityPlot = Map.GetPlot(sx, sy)
assert(cityPlot, "BAD_SPY_PLOT")
print("SPY_POS|(" .. tostring(sx) .. "," .. tostring(sy) .. ")|owner=P" .. tostring(cityPlot:GetOwner()))
for op in GameInfo.UnitOperations() do
    if op.CategoryInUI == "OFFENSIVESPY" or op.OperationType == "UNITOPERATION_SPY_COUNTERSPY" then
        local canStart, results = UnitManager.CanStartOperation(spy, op.Hash, cityPlot, false, true)
        if canStart then
            local pts = {{}}
            if results and results[UnitOperationResults.PLOTS] then
                for _, pidx in ipairs(results[UnitOperationResults.PLOTS]) do
                    local pt = Map.GetPlotByIndex(pidx)
                    if pt then table.insert(pts, string.format("(%d,%d)", pt:GetX(), pt:GetY())) end
                end
            end
            print("SPY_OP|" .. op.OperationType .. "|plots=" .. table.concat(pts, ","))
        end
    end
end''',
            sleep_s=0.1,
        )
        return None

    if sub == "mission":
        if len(args) < 2:
            raise ValueError("Usage: turn_helper.py spy mission <uid> <OP_TYPE> [x y]")
        op_name = args[1].upper().strip()
        if not op_name.startswith("UNITOPERATION_"):
            if op_name.startswith("SPY_"):
                op_name = "UNITOPERATION_" + op_name
            else:
                op_name = "UNITOPERATION_SPY_" + op_name
        has_xy = len(args) >= 4
        tx = int(args[2]) if has_xy else -1
        ty = int(args[3]) if has_xy else -1
        _run_lua_lines(
            c,
            f'''
local me = Game.GetLocalPlayer()
local spy = Players[me]:GetUnits():FindID({uid})
assert(spy, "UNIT_NOT_FOUND:{uid}")
local row = GameInfo.UnitOperations[{_lua_quote(op_name)}]
assert(row, "UNKNOWN_SPY_OP:" .. {_lua_quote(op_name)})
local sx, sy = spy:GetX(), spy:GetY()
local cityPlot = Map.GetPlot(sx, sy)
assert(cityPlot, "BAD_SPY_PLOT")
local tx, ty = {tx}, {ty}
if tx < 0 or ty < 0 then
    local canStart, results = UnitManager.CanStartOperation(spy, row.Hash, cityPlot, false, true)
    assert(canStart, "CANNOT_SPY_MISSION|" .. row.OperationType)
    if results and results[UnitOperationResults.PLOTS] and #results[UnitOperationResults.PLOTS] > 0 then
        local pt = Map.GetPlotByIndex(results[UnitOperationResults.PLOTS][1])
        if pt then tx, ty = pt:GetX(), pt:GetY() end
    end
    if tx < 0 or ty < 0 then tx, ty = sx, sy end
end
local tp = {{ [UnitOperationTypes.PARAM_X] = tx, [UnitOperationTypes.PARAM_Y] = ty }}
UnitManager.RequestOperation(spy, row.Hash, tp)
print(string.format("OK:SPY_MISSION_SENT|uid={uid}|op=%s|pos=(%d,%d)", row.OperationType, tx, ty))''',
            sleep_s=0.6,
        )
        return _finish_mutation(c, no_snap=no_snap)

    raise ValueError("Usage: turn_helper.py spy <list|travel|ops|mission> <uid> ...")


def wc_cmd(c, args, no_snap=False):
    if not args:
        raise ValueError("Usage: turn_helper.py wc <inspect|vote|submit>")
    sub = args[0].lower().strip()
    if sub == "inspect":
        _run_lua_lines(
            c,
            '''
local wc = Game.GetWorldCongress()
assert(wc, "NO_WORLD_CONGRESS")
local res = wc:GetResolutions(Game.GetLocalPlayer())
for i, r in ipairs(res or {}) do
    local tgs = {}
    for _, tg in ipairs(r.PossibleTargets or {}) do table.insert(tgs, tostring(tg)) end
    print(string.format("WC_RES|%d|type=%s|name=%s|targets=%s", i, tostring(r.Type), tostring(r.Name), table.concat(tgs, ",")))
end''',
            sleep_s=0.1,
        )
        return None
    if sub == "vote":
        if len(args) < 5:
            raise ValueError("Usage: turn_helper.py wc vote <res_type_hash> <option> <selection> <votes>")
        rtype, opt, sel, votes = int(args[1]), int(args[2]), int(args[3]), int(args[4])
        _run_lua_lines(
            c,
            f'''
UI.RequestPlayerOperation(Game.GetLocalPlayer(), PlayerOperations.WORLD_CONGRESS_RESOLUTION_VOTE, {{
    [PlayerOperations.PARAM_RESOLUTION_TYPE] = {rtype},
    [PlayerOperations.PARAM_RESOLUTION_OPTION] = {opt},
    [PlayerOperations.PARAM_RESOLUTION_SELECTION] = {sel},
    [PlayerOperations.PARAM_WORLD_CONGRESS_VOTES] = {votes},
}})
print("OK:WC_VOTED|type={rtype}|opt={opt}|sel={sel}|votes={votes}")''',
            sleep_s=0.3,
        )
        return None
    if sub == "submit":
        _run_lua_lines(
            c,
            '''
UI.RequestPlayerOperation(Game.GetLocalPlayer(), PlayerOperations.WORLD_CONGRESS_SUBMIT_TURN, {})
print("OK:WC_SUBMITTED")''',
            sleep_s=0.5,
        )
        return _finish_mutation(c, no_snap=no_snap)
    raise ValueError(f"Unknown wc subcommand '{sub}'")


def mapscan_cmd(c, x1, y1, x2, y2, detail=False, owned_only=False):
    x1, y1, x2, y2 = int(x1), int(y1), int(x2), int(y2)
    xlo, xhi = min(x1, x2), max(x1, x2)
    ylo, yhi = min(y1, y2), max(y1, y2)
    det_flag = "true" if detail else "false"
    own_flag = "true" if owned_only else "false"
    _run_lua_lines(
        c,
        f'''
local me = Game.GetLocalPlayer()
local p = Players[me]
local pr = p:GetResources()
local vis = PlayersVisibility[me]
local detail = {det_flag}
local ownedOnly = {own_flag}
print(string.format("MAPSCAN x=%d..%d y=%d..%d (?=fog ~=water #=mountain B=ours letter/id=other .=land)", {xlo}, {xhi}, {ylo}, {yhi}))
local details = {{}}
for y = {yhi}, {ylo}, -1 do
    local row = string.format("y=%3d: ", y)
    for x = {xlo}, {xhi} do
        local pl = Map.GetPlot(x, y)
        if not pl or not vis:IsRevealed(x, y) then
            row = row .. "?"
        elseif pl:IsWater() then
            row = row .. "~"
        elseif pl:IsImpassable() then
            row = row .. "#"
        else
            local o = pl:GetOwner()
            if o == me then row = row .. "B"
            elseif o >= 0 and o < 10 then row = row .. tostring(o)
            elseif o >= 10 and o < 63 then row = row .. "C"
            else row = row .. "." end
        end
        if detail and pl and vis:IsRevealed(x, y) then
            local o = pl:GetOwner()
            if (not ownedOnly) or (o == me) then
                local impI = pl:GetImprovementType()
                local distI = pl:GetDistrictType()
                local resI = pl:GetResourceType()
                local featI = pl:GetFeatureType()
                local resRow = (resI and resI >= 0) and GameInfo.Resources[resI] or nil
                local resVis = (resRow ~= nil) and pr and pr:IsResourceVisible(resRow.Hash)
                local featRow = (featI and featI >= 0) and GameInfo.Features[featI] or nil
                local featName = featRow and featRow.FeatureType or ""
                local isNW = pl:IsNaturalWonder()
                local isPil = pl:IsImprovementPillaged()
                local isRiver = pl:IsRiver()
                local appeal = 0
                pcall(function() appeal = pl:GetAppeal() or 0 end)
                local interesting = (o == me) or (impI and impI >= 0) or (distI and distI >= 0) or resVis or isNW or isPil or (featName ~= "") or pl:IsHills() or isRiver
                if interesting and (not pl:IsWater() or resVis or (impI and impI >= 0) or (distI and distI >= 0)) then
                    local tags = {{}}
                    if pl:IsWater() then table.insert(tags, "WATER") end
                    if pl:IsHills() then table.insert(tags, "HILLS") end
                    if isRiver then table.insert(tags, "RIVER") end
                    if pl:IsFreshWater() then table.insert(tags, "FW") end
                    if featName ~= "" then table.insert(tags, "FEAT:" .. featName:gsub("FEATURE_", "")) end
                    if isNW then table.insert(tags, "NAT_WONDER") end
                    if resVis then table.insert(tags, "RES:" .. resRow.ResourceType:gsub("RESOURCE_", "")) end
                    if impI and impI >= 0 and GameInfo.Improvements[impI] then
                        table.insert(tags, "IMP:" .. GameInfo.Improvements[impI].ImprovementType:gsub("IMPROVEMENT_", "") .. (isPil and "(PILLAGED)" or ""))
                    end
                    if distI and distI >= 0 and GameInfo.Districts[distI] then
                        table.insert(tags, "DIST:" .. GameInfo.Districts[distI].DistrictType:gsub("DISTRICT_", ""))
                    end
                    if appeal >= 2 then table.insert(tags, "APP:" .. tostring(appeal)) end
                    if #tags > 0 then
                        table.insert(details, string.format("TILE|(%d,%d)|own=P%d|%s", x, y, o, table.concat(tags, ",")))
                    end
                end
            end
        end
    end
    print(row)
end
for _, d in ipairs(details) do print(d) end''',
        sleep_s=0.05,
    )


# --- Run #4 Game Modes & Tactical Helpers (Barbarian Clans, Monopolies/Corps, Settler, Parks, Batch) ---

def clan_cmd(c, sub, args, no_snap=False):
    sub = sub.lower().strip()
    if sub == "list":
        _run_lua_lines(
            c,
            '''
local me = Game.GetLocalPlayer()
local p = Players[me]
local vis = PlayersVisibility[me]
local bm = Game.GetBarbarianManager and Game.GetBarbarianManager() or nil
if not bm then print("ERR:BARBARIAN_CLANS_MODE_NOT_ACTIVE"); return end
local campRow = GameInfo.Improvements["IMPROVEMENT_BARBARIAN_CAMP"]
assert(campRow, "NO_BARB_CAMP_IMPROVEMENT")
local campIdx = campRow.Index
local mapW, mapH = Map.GetGridSize()
local cityCoords = {}
for _, ct in p:GetCities():Members() do table.insert(cityCoords, {ct:GetX(), ct:GetY()}) end
local function cleanTxt(s)
    s = tostring(s or ""):gsub("%[ICON_[^%]]+%]", ""):gsub("%[COLOR:[^%]]+%]", ""):gsub("%[ENDCOLOR%]", ""):gsub("%[NEWLINE%]", " "):gsub("|", "/")
    return (s:gsub("%s+", " "):gsub("^%s+", ""):gsub("%s+$", ""))
end
local function fmtRes(res)
    local out = {}
    if res and PlayerOperationResults then
        if res[PlayerOperationResults.ADDITIONAL_DESCRIPTION] then
            for _, v in ipairs(res[PlayerOperationResults.ADDITIONAL_DESCRIPTION]) do table.insert(out, cleanTxt(Locale.Lookup(v))) end
        end
        if res[PlayerOperationResults.FAILURE_REASONS] then
            for _, v in ipairs(res[PlayerOperationResults.FAILURE_REASONS]) do table.insert(out, "FAIL:" .. cleanTxt(Locale.Lookup(v))) end
        end
    end
    return table.concat(out, " ; ")
end
local found = 0
for py = 0, mapH - 1 do
    for px = 0, mapW - 1 do
        if vis and vis:IsRevealed(px, py) then
            local pl = Map.GetPlot(px, py)
            if pl and pl:GetImprovementType() == campIdx then
                local tIdx = bm:GetTribeIndexAtLocation(px, py)
                if tIdx and tIdx >= 0 then
                    found = found + 1
                    local nt = bm:GetTribeNameType(tIdx)
                    local tName = (nt and GameInfo.BarbarianTribeNames[nt]) and Locale.Lookup(GameInfo.BarbarianTribeNames[nt].TribeDisplayName) or ("CLAN_" .. tIdx)
                    local tt = bm:GetTribeType(tIdx)
                    local tType = (tt and GameInfo.BarbarianTribes[tt]) and GameInfo.BarbarianTribes[tt].TribeType or "UNKNOWN"
                    local cPts = bm:GetTribeConversionPoints(tIdx) or -1
                    local cReq = bm:GetTribeConversionPointsRequired(tIdx) or 0
                    local bribeRem = bm.GetTribeBribeTurnsRemaining and (bm:GetTribeBribeTurnsRemaining(tIdx, me) or 0) or 0
                    local minD = 99
                    for _, cc in ipairs(cityCoords) do local d = Map.GetPlotDistance(px, py, cc[1], cc[2]); if d < minD then minD = d end end
                    local tp = { [PlayerOperations.PARAM_PLOT_ONE] = pl:GetIndex() }
                    local bHire, rHire = UI.CanStartPlayerOperation(me, PlayerOperations.HIRE_CLAN, tp, false)
                    local bBribe, rBribe = UI.CanStartPlayerOperation(me, PlayerOperations.BRIBE_CLAN, tp, false)
                    local bRansom, rRansom = UI.CanStartPlayerOperation(me, PlayerOperations.RANSOM_CLAN, tp, false)
                    local bIncite, rIncite = UI.CanStartPlayerOperation(me, PlayerOperations.INCITE_CLAN, tp, false)
                    print(string.format("CLAN_INFO|idx=%d|%s|%s|(%d,%d)|dCity=%d|conv=%d/%d|bribeRem=%d",
                        tIdx, cleanTxt(tName), tType, px, py, minD, cPts, cReq, bribeRem))
                    print("  HIRE=" .. tostring(bHire) .. "|" .. fmtRes(rHire))
                    print("  BRIBE=" .. tostring(bBribe) .. "|" .. fmtRes(rBribe))
                    if bRansom then print("  RANSOM=true|" .. fmtRes(rRansom)) end
                    if bIncite then
                        local tgts = {}
                        pcall(function()
                            for _, targetPid in ipairs(bm:GetTribeInciteTargets(tIdx, me) or {}) do
                                local civ = PlayerConfigurations[targetPid] and tostring(PlayerConfigurations[targetPid]:GetCivilizationTypeName()):gsub("CIVILIZATION_", "") or ("P" .. targetPid)
                                local cost = 0
                                pcall(function() cost = bm:GetTribeInciteCost(tIdx, me, targetPid) or 0 end)
                                table.insert(tgts, string.format("P%d:%s(%dG)", targetPid, civ, cost))
                            end
                        end)
                        print("  INCITE=true|targets=" .. table.concat(tgts, ","))
                    else
                        print("  INCITE=false|" .. fmtRes(rIncite))
                    end
                end
            end
        end
    end
end
print("CLAN_LIST_COUNT=" .. tostring(found))''',
            sleep_s=0.1,
        )
        return None

    op_map = {
        "hire": "HIRE_CLAN",
        "bribe": "BRIBE_CLAN",
        "ransom": "RANSOM_CLAN",
        "incite": "INCITE_CLAN",
    }
    if sub not in op_map:
        raise ValueError("Usage: turn_helper.py clan <list | hire <x> <y> | bribe <x> <y> | ransom <x> <y> | incite <x> <y> <target_pid>>")
    if len(args) < (3 if sub == "incite" else 2):
        raise ValueError(f"Missing arguments for `clan {sub}`")
    x, y = int(args[0]), int(args[1])
    op_name = op_map[sub]
    extra_lua = f"tp[PlayerOperations.PARAM_OTHER_PLAYER] = {int(args[2])}" if sub == "incite" else ""
    _run_lua_lines(
        c,
        f'''
local me = Game.GetLocalPlayer()
local pl = Map.GetPlot({x}, {y})
assert(pl, "BAD_PLOT:({x},{y})")
local tp = {{ [PlayerOperations.PARAM_PLOT_ONE] = pl:GetIndex() }}
{extra_lua}
local bCan, tRes = UI.CanStartPlayerOperation(me, PlayerOperations.{op_name}, tp, false)
if not bCan then
    local fails = {{}}
    if tRes and PlayerOperationResults and tRes[PlayerOperationResults.FAILURE_REASONS] then
        for _, v in ipairs(tRes[PlayerOperationResults.FAILURE_REASONS]) do table.insert(fails, tostring(Locale.Lookup(v))) end
    end
    print("ERR:CANNOT_{op_name}|({x},{y})|reasons=" .. table.concat(fails, "; "))
    return
end
local gBefore = Players[me]:GetTreasury():GetGoldBalance()
UI.RequestPlayerOperation(me, PlayerOperations.{op_name}, tp)
print(string.format("OK:{op_name}_SENT|({x},{y})|goldBefore=%.1f", gBefore))''',
        sleep_s=0.55,
    )
    return _finish_mutation(c, no_snap=no_snap)


def corp_cmd(c, sub, args, no_snap=False):
    sub = sub.lower().strip()
    if sub == "status":
        _run_lua_lines(
            c,
            '''
local me = Game.GetLocalPlayer()
local p = Players[me]
local dip = p:GetDiplomacy()
local econ = Game.GetEconomicManager and Game.GetEconomicManager() or nil
if not econ then print("ERR:MONOPOLIES_MODE_NOT_ACTIVE"); return end
local mapRes = econ:GetMapResources() or {}
local luxCnt, bldgCnt = 0, 0
for row in GameInfo.Resources() do
    if row.ResourceClassType == "RESOURCECLASS_LUXURY" then
        local mTot = mapRes[row.Index] or 0
        if mTot > 0 then
            local ctrl = econ:GetNumControlledResources(me, row.Index) or 0
            local monoPid = econ:GetResourceMonopolyPlayer(row.Index) or -1
            local corpName = ""
            pcall(function() corpName = econ:GetCorporationName(me, row.Index) or "" end)
            if ctrl > 0 or monoPid >= 0 or corpName ~= "" then
                luxCnt = luxCnt + 1
                local mLbl = "NONE"
                if monoPid >= 0 then
                    mLbl = (monoPid == me or (dip and dip:HasMet(monoPid)))
                        and ("P" .. monoPid .. ":" .. tostring(PlayerConfigurations[monoPid]:GetCivilizationTypeName()):gsub("CIVILIZATION_", ""))
                        or ("UNMET_" .. monoPid)
                end
                print(string.format("CORP_LUX|%s|ours=%d/%d|monopoly=%s|corp=%s",
                    (row.ResourceType:gsub("RESOURCE_", "")), ctrl, mTot, mLbl, corpName ~= "" and corpName or "NONE"))
            end
        end
    end
end
for _, ct in p:GetCities():Members() do
    local cid = ct:GetID()
    local cname = (Locale.Lookup(ct:GetName()):gsub("|", "/"))
    local cb = ct:GetBuildings()
    if cb then
        for _, bName in ipairs({"BUILDING_STOCK_EXCHANGE", "BUILDING_SEAPORT"}) do
            local br = GameInfo.Buildings[bName]
            if br and cb:HasBuilding(br.Index) then
                bldgCnt = bldgCnt + 1
                local nSlots = cb:GetNumGreatWorkSlots(br.Index) or 0
                local items = {}
                for s = 0, nSlots - 1 do
                    local gwIdx = cb:GetGreatWorkInSlot(br.Index, s)
                    if gwIdx and gwIdx >= 0 then
                        local gwT = cb:GetGreatWorkTypeFromIndex(gwIdx)
                        local gwR = gwT and GameInfo.GreatWorks[gwT] or nil
                        table.insert(items, string.format("slot%d:idx=%d:%s", s, gwIdx, gwR and (gwR.GreatWorkType:gsub("GREATWORK_", "")) or "?"))
                    else
                        table.insert(items, string.format("slot%d:EMPTY", s))
                    end
                end
                print(string.format("CORP_SLOTS|cid=%d|%s|%s|bIdx=%d|%s", cid, cname, bName, br.Index, table.concat(items, ",")))
            end
        end
    end
end
print(string.format("CORP_STATUS|lux=%d|slot_buildings=%d", luxCnt, bldgCnt))''',
            sleep_s=0.1,
        )
        return None

    if sub == "product":
        if len(args) < 2:
            raise ValueError("Usage: turn_helper.py corp product <city_id> <LUXURY>")
        cid = int(args[0])
        lux = args[1].upper().strip().replace("RESOURCE_", "")
        proj_name = f"PROJECT_CREATE_CORPORATION_PRODUCT_{lux}"
        return build_cmd(c, cid, "project", proj_name, no_snap=no_snap)

    if sub in ("slot", "move"):
        if len(args) < 6:
            raise ValueError("Usage: turn_helper.py corp slot <src_cid> <src_bldg> <gw_idx> <dst_cid> <dst_bldg> <dst_slot>")
        src_cid, src_bldg, gw_idx = int(args[0]), args[1].upper().strip(), int(args[2])
        dst_cid, dst_bldg, dst_slot = int(args[3]), args[4].upper().strip(), int(args[5])
        if not src_bldg.startswith("BUILDING_"):
            src_bldg = "BUILDING_" + src_bldg
        if not dst_bldg.startswith("BUILDING_"):
            dst_bldg = "BUILDING_" + dst_bldg
        _run_lua_lines(
            c,
            f'''
local me = Game.GetLocalPlayer()
local sRow = GameInfo.Buildings[{_lua_quote(src_bldg)}]
local dRow = GameInfo.Buildings[{_lua_quote(dst_bldg)}]
assert(sRow and type(sRow.Index) == "number", "UNKNOWN_SRC_BUILDING:" .. {_lua_quote(src_bldg)})
assert(dRow and type(dRow.Index) == "number", "UNKNOWN_DST_BUILDING:" .. {_lua_quote(dst_bldg)})
UI.RequestPlayerOperation(me, PlayerOperations.MOVE_GREAT_WORK, {{
    [PlayerOperations.PARAM_PLAYER_ONE] = me,
    [PlayerOperations.PARAM_CITY_SRC] = {src_cid},
    [PlayerOperations.PARAM_CITY_DEST] = {dst_cid},
    [PlayerOperations.PARAM_BUILDING_SRC] = sRow.Index,
    [PlayerOperations.PARAM_BUILDING_DEST] = dRow.Index,
    [PlayerOperations.PARAM_GREAT_WORK_INDEX] = {gw_idx},
    [PlayerOperations.PARAM_SLOT] = {dst_slot},
}})
print("OK:MOVE_GREAT_WORK_SENT|gw={gw_idx}|from={src_cid}:" .. sRow.BuildingType .. "|to={dst_cid}:" .. dRow.BuildingType .. ":slot={dst_slot}")''',
            sleep_s=0.5,
        )
        return _finish_mutation(c, no_snap=no_snap)

    raise ValueError("Usage: turn_helper.py corp <status | product <cid> <LUXURY> | slot <src_cid> <src_bldg> <gw_idx> <dst_cid> <dst_bldg> <dst_slot>>")


def settle_cmd(c, sub="scan", uid=None):
    if sub.lower().strip() != "scan":
        raise ValueError("Usage: turn_helper.py settle scan [settler_uid]")
    uid_val = int(uid) if uid is not None else -1
    _run_lua_lines(
        c,
        f'''
local me = Game.GetLocalPlayer()
local p = Players[me]
local pr = p:GetResources()
local vis = PlayersVisibility[me]
local mapW, mapH = Map.GetGridSize()
local loyMap = {{}}
pcall(function() loyMap = Map.GetContinentPlotsLoyalty() or {{}} end)
local grandAI = p:GetGrandStrategicAI()
local recs = (grandAI and grandAI.GetSettlementRecommendations) and (grandAI:GetSettlementRecommendations(8) or {{}}) or {{}}
local refX, refY = -1, -1
if {uid_val} >= 0 then
    local su = p:GetUnits():FindID({uid_val})
    if su then refX, refY = su:GetX(), su:GetY() end
end
local allCities = {{}}
for pid = 0, 62 do
    if Players[pid] and Players[pid]:IsAlive() then
        for _, ct in Players[pid]:GetCities():Members() do
            table.insert(allCities, {{ct:GetX(), ct:GetY(), pid}})
        end
    end
end
local cnt = 0
for _, rec in pairs(recs) do
    local pidx = rec.SettlingLocation
    local pl = pidx and Map.GetPlotByIndex(pidx) or nil
    if pl and vis and vis:IsRevealed(pl:GetX(), pl:GetY()) then
        cnt = cnt + 1
        local sx, sy = pl:GetX(), pl:GetY()
        local loy = loyMap[pidx] or 0
        local fw = pl:IsFreshWater()
        local coast = pl:IsCoastalLand()
        local minD = 99
        for _, cc in ipairs(allCities) do
            local d = Map.GetPlotDistance(sx, sy, cc[1], cc[2])
            if d < minD then minD = d end
        end
        local luxs, strats, hills, woods = {{}}, {{}}, 0, 0
        for dx = -2, 2 do
            for dy = -2, 2 do
                local px = (sx + dx) % mapW
                local py = sy + dy
                if py >= 0 and py < mapH and Map.GetPlotDistance(sx, sy, px, py) <= 2 then
                    local np = Map.GetPlot(px, py)
                    if np and vis:IsRevealed(px, py) then
                        if np:IsHills() and not np:IsNaturalWonder() then hills = hills + 1 end
                        local fI = np:GetFeatureType()
                        if fI and fI >= 0 and GameInfo.Features[fI] then
                            local ft = GameInfo.Features[fI].FeatureType
                            if ft == "FEATURE_FOREST" or ft == "FEATURE_JUNGLE" then woods = woods + 1 end
                        end
                        local rI = np:GetResourceType()
                        if rI and rI >= 0 and GameInfo.Resources[rI] and pr and pr:IsResourceVisible(GameInfo.Resources[rI].Hash) then
                            local rr = GameInfo.Resources[rI]
                            if rr.ResourceClassType == "RESOURCECLASS_LUXURY" then table.insert(luxs, (rr.ResourceType:gsub("RESOURCE_", "")))
                            elseif rr.ResourceClassType == "RESOURCECLASS_STRATEGIC" then table.insert(strats, (rr.ResourceType:gsub("RESOURCE_", ""))) end
                        end
                    end
                end
            end
        end
        local dRef = (refX >= 0) and Map.GetPlotDistance(sx, sy, refX, refY) or -1
        print(string.format("SETTLE_REC|(%d,%d)|fw=%s|coast=%s|loy=%d|dCity=%d|dUnit=%d|hills=%d|woods=%d|lux=%s|strat=%s",
            sx, sy, tostring(fw), tostring(coast), loy, minD, dRef, hills, woods,
            table.concat(luxs, ","), table.concat(strats, ",")))
    end
end
print("SETTLE_REC_COUNT=" .. tostring(cnt))''',
        sleep_s=0.1,
    )


def park_cmd(c, sub="scan"):
    if sub.lower().strip() != "scan":
        raise ValueError("Usage: turn_helper.py park scan")
    _run_lua_lines(
        c,
        '''
local me = Game.GetLocalPlayer()
local np = Game.GetNationalParks and Game.GetNationalParks() or nil
if not np then print("ERR:NO_NATIONAL_PARKS_API"); return end
local tiles = np:GetPossibleParkTiles(me) or {}
local coords = {}
for _, pidx in ipairs(tiles) do
    local pl = Map.GetPlotByIndex(pidx)
    if pl then table.insert(coords, string.format("(%d,%d)", pl:GetX(), pl:GetY())) end
end
print("PARK_TILES|" .. tostring(#coords) .. "|" .. table.concat(coords, ","))''',
        sleep_s=0.1,
    )


def _dispatch_one(c, argv, force_no_snap=False):
    pos, opts = _clean_flags(
        argv,
        flags_with_val={"min-val", "max-gold", "max-gpt", "cmds", "auto-next", "stop-turn"},
    )
    if not pos:
        pos = ["summary"]
    cmd = pos[0].lower()
    no_snap = force_no_snap or bool(opts.get("no-snap"))
    no_close = bool(opts.get("no-close")) or bool(opts.get("no-close-ui"))

    if cmd == "summary":
        for l in get_summary(c):
            print(l)
        for l in check_blockers(c):
            print(l)
    elif cmd == "snapshot":
        export_snapshot(c)
    elif cmd == "verify":
        return pre_endturn_check(c, strict=True, allow_unmoved=bool(opts.get("allow-unmoved")), verify_only=True)
    elif cmd == "skip" and len(pos) >= 3:
        skip_unit_cmd(c, pos[1], pos[2])
    elif cmd == "unitstats" and len(pos) >= 2:
        unitstats_cmd(pos[1])
    elif cmd == "end":
        auto_next = max(0, min(int(opts.get("auto-next", 0) or 0), 10))
        stop_turn = int(opts["stop-turn"]) if opts.get("stop-turn") is not None else None
        target_path = os.environ.get("CIV6_SNAPSHOT_PATH", SNAPSHOT_JSON_PATH)
        if not bool(opts.get("no-check")):
            if not pre_endturn_check(
                c,
                strict=bool(opts.get("strict")),
                force=bool(opts.get("force")),
                allow_unmoved=bool(opts.get("allow-unmoved")),
            ):
                return False
        prev_snap = None
        if auto_next > 0:
            try:
                with open(target_path, "r", encoding="utf-8") as sf:
                    prev_snap = json.load(sf)
            except Exception:
                prev_snap = export_snapshot(c, quiet=True, update_prev=False)
        end_turn_and_wait(c)
        if no_snap and auto_next == 0:
            return True
        snap = export_snapshot(c, quiet=(auto_next > 0), update_prev=True)
        if auto_next > 0:
            skipped = 0
            stop_reason = f"MAX_AUTO_NEXT:{auto_next}"
            while True:
                ua = snap.get("unit_alerts", {})
                if ua.get("lost_units") or ua.get("critical_hp"):
                    stop_reason = "UNIT_LOSS_OR_CRITICAL_HP"
                    break
                if skipped >= auto_next:
                    stop_reason = f"MAX_AUTO_NEXT:{auto_next}"
                    break
                can_skip, reason = should_auto_next_turn(prev_snap, snap, stop_turn=stop_turn)
                if not can_skip:
                    stop_reason = reason
                    break
                skipped += 1
                cur_t = snap.get("meta", {}).get("turn", -1)
                print(f"AUTO_NEXT|skip={skipped}/{auto_next}|T{cur_t}->next|reason={reason}")
                prev_snap = snap
                end_turn_and_wait(c)
                snap = export_snapshot(c, quiet=True, update_prev=True)
            _print_export_output(snap, target_path)
            print(f"AUTO_NEXT_STOP|skipped={skipped}|turn={snap.get('meta', {}).get('turn', -1)}|reason={stop_reason}")
        ua = snap.get("unit_alerts", {})
        if ua.get("lost_units") or ua.get("critical_hp"):
            print("EARLY_STOP_ALERT|UNIT_LOSS_OR_CRITICAL_HP_DETECTED")
            return False
        return True
    elif cmd == "close":
        close_popups(c, skip_diplomacy=bool(opts.get("skip-diplomacy")))
    elif cmd == "delegate" and len(pos) > 1:
        send_delegation(c, pos[1], no_snap=no_snap)
    elif cmd == "governor" and len(pos) >= 3:
        governor_cmd(c, pos[1], pos[2], pos[3] if len(pos) > 3 else None, pos[4] if len(pos) > 4 else None)
    elif cmd in ("act", "act_end"):
        act_and_end(
            c, pos[1] if len(pos) > 1 else "",
            auto_fortify=bool(opts.get("fortify")),
            strict=bool(opts.get("strict")),
            force=bool(opts.get("force")),
            no_check=bool(opts.get("no-check")),
        )
    elif cmd == "actfile" and len(pos) > 1:
        act_and_end(
            c, read_lua_file(pos[1]),
            auto_fortify=bool(opts.get("fortify")),
            strict=bool(opts.get("strict")),
            force=bool(opts.get("force")),
            no_check=bool(opts.get("no-check")),
        )
    elif cmd == "run" and len(pos) > 1:
        run_only(c, read_lua_file(pos[1]), close_ui=(not no_close), skip_diplomacy=no_close, no_snap=no_snap)
    elif cmd == "runend" and len(pos) > 1:
        act_and_end(
            c, read_lua_file(pos[1]),
            auto_fortify=bool(opts.get("fortify")),
            strict=bool(opts.get("strict")),
            force=bool(opts.get("force")),
            no_check=bool(opts.get("no-check")),
        )
    elif cmd == "faststep":
        max_t = int(pos[1]) if len(pos) > 1 else 3
        code = read_lua_file(pos[2]) if len(pos) > 2 and pos[2] not in ("", "-", "none", "NONE") else ""
        faststep(c, max_turns=max_t, lua_code=code)
    elif cmd == "deal" and len(pos) >= 2:
        sub = pos[1].lower()
        if sub == "scan":
            deal_scan(c, pos[2] if len(pos) > 2 else None)
        elif sub == "sell" and len(pos) >= 4:
            kind = pos[3]
            k_low = kind.lower()
            if k_low in ("luxury", "strategic", "resource"):
                item = pos[4] if len(pos) > 4 else None
                amt = pos[5] if len(pos) > 5 else None
            elif k_low in ("favor", "open_borders"):
                item = None
                amt = pos[4] if len(pos) > 4 else None
            else:
                # e.g. `deal sell 11 horses 70`
                item = pos[4] if len(pos) > 4 else None
                amt = pos[5] if len(pos) > 5 else None
            deal_sell(
                c, pos[2], kind, item, amt,
                lump_only=bool(opts.get("lump-only")),
                gpt_only=bool(opts.get("gpt")),
                min_val=int(opts.get("min-val", 50)),
                allow_critical=bool(opts.get("allow-critical")),
                dry_run=bool(opts.get("dry-run")),
                no_snap=no_snap,
            )
        elif sub == "buy" and len(pos) >= 4:
            kind = pos[3]
            k_low = kind.lower()
            if k_low in ("luxury", "strategic", "resource"):
                item = pos[4] if len(pos) > 4 else None
                amt = pos[5] if len(pos) > 5 else None
            else:
                item = pos[4] if len(pos) > 4 else None
                amt = pos[5] if len(pos) > 5 else None
            deal_buy(
                c, pos[2], kind, item, amt,
                max_gold=int(opts.get("max-gold", 400)),
                max_gpt=int(opts.get("max-gpt", 20)),
                dry_run=bool(opts.get("dry-run")),
                no_snap=no_snap,
            )
        elif sub == "best" and len(pos) >= 3:
            kind = pos[2]
            k_low = kind.lower()
            if k_low in ("luxury", "strategic", "resource"):
                item = pos[3] if len(pos) > 3 else None
                amt = pos[4] if len(pos) > 4 else None
            elif k_low in ("favor", "open_borders"):
                item = None
                amt = pos[3] if len(pos) > 3 else None
            else:
                item = pos[3] if len(pos) > 3 else None
                amt = pos[4] if len(pos) > 4 else None
            deal_best(
                c, kind, item, amt,
                lump_only=bool(opts.get("lump-only")),
                gpt_only=bool(opts.get("gpt")),
                min_val=int(opts.get("min-val", 50)),
                allow_critical=bool(opts.get("allow-critical")),
                dry_run=bool(opts.get("dry-run")),
                no_snap=no_snap,
            )
        elif sub == "peace" and len(pos) >= 3:
            deal_peace(
                c, pos[2],
                max_gold=int(opts.get("max-gold", 150)),
                max_gpt=int(opts.get("max-gpt", 10)),
                dry_run=bool(opts.get("dry-run")),
                no_snap=no_snap,
            )
        else:
            raise ValueError("Usage: turn_helper.py deal scan|sell|buy|best|peace ...")
    elif cmd == "diplo" and len(pos) >= 3:
        diplo_cmd(c, pos[1], pos[2], no_snap=no_snap)
    elif cmd == "policy" and len(pos) >= 2:
        policy_cmd(c, pos[1], pos[2:], no_snap=no_snap)
    elif cmd == "gov" and len(pos) >= 2:
        gov_cmd(c, pos[1], no_snap=no_snap)
    elif cmd == "move" and len(pos) >= 4:
        move_cmd(c, pos[1], pos[2], pos[3], attack=bool(opts.get("attack")), no_snap=no_snap)
    elif cmd == "ranged" and len(pos) >= 4:
        ranged_cmd(c, pos[1], pos[2], pos[3], no_snap=no_snap)
    elif cmd == "citystrike" and len(pos) >= 4:
        citystrike_cmd(c, pos[1], pos[2], pos[3], no_snap=no_snap)
    elif cmd == "air" and len(pos) >= 3:
        air_cmd(c, pos[1], pos[2], pos[3] if len(pos) > 3 else None, pos[4] if len(pos) > 4 else None, no_snap=no_snap)
    elif cmd == "unitcmd" and len(pos) >= 3:
        unit_cmd(c, pos[1], pos[2], pos[3] if len(pos) > 3 else None, confirm=bool(opts.get("confirm")), no_snap=no_snap)
    elif cmd == "build" and len(pos) >= 3:
        build_cmd(
            c, pos[1], pos[2],
            pos[3] if len(pos) > 3 else None,
            pos[4] if len(pos) > 4 else None,
            pos[5] if len(pos) > 5 else None,
            no_snap=no_snap,
        )
    elif cmd == "purchase" and len(pos) >= 3:
        purchase_cmd(
            c, pos[1], pos[2],
            pos[3] if len(pos) > 3 else None,
            pos[4] if len(pos) > 4 else "gold",
            pos[5] if len(pos) > 5 else "standard",
            no_snap=no_snap,
        )
    elif cmd == "buyplot" and len(pos) >= 4:
        buyplot_cmd(c, pos[1], pos[2], pos[3], no_snap=no_snap)
    elif cmd == "keepcity":
        keepcity_cmd(c, pos[1] if len(pos) > 1 else "keep", no_snap=no_snap)
    elif cmd == "research" and len(pos) >= 2:
        research_cmd(c, pos[1], no_snap=no_snap)
    elif cmd == "civic" and len(pos) >= 2:
        civic_cmd(c, pos[1], no_snap=no_snap)
    elif cmd == "envoy" and len(pos) >= 2:
        envoy_cmd(c, pos[1], pos[2] if len(pos) > 2 else 1, no_snap=no_snap)
    elif cmd == "levy" and len(pos) >= 2:
        levy_cmd(c, pos[1], no_snap=no_snap)
    elif cmd == "gp" and len(pos) >= 3:
        gp_cmd(c, pos[1], pos[2], pos[3] if len(pos) > 3 else None, no_snap=no_snap)
    elif cmd == "commemorate" and len(pos) >= 2:
        commemorate_cmd(c, pos[1], no_snap=no_snap)
    elif cmd == "pantheon" and len(pos) >= 2:
        pantheon_cmd(c, pos[1], no_snap=no_snap)
    elif cmd == "traderoute" and len(pos) >= 3:
        traderoute_cmd(c, pos[1], pos[2], pos[3] if len(pos) > 3 else None, pos[4] if len(pos) > 4 else None, no_snap=no_snap)
    elif cmd == "wc":
        wc_cmd(c, pos[1:], no_snap=no_snap)
    elif cmd == "spy" and len(pos) >= 2:
        spy_cmd(c, pos[1], pos[2:], no_snap=no_snap)
    elif cmd == "mapscan" and len(pos) >= 5:
        mapscan_cmd(c, pos[1], pos[2], pos[3], pos[4], detail=bool(opts.get("detail")), owned_only=bool(opts.get("owned-only")))
    elif cmd == "clan" and len(pos) >= 2:
        clan_cmd(c, pos[1], pos[2:], no_snap=no_snap)
    elif cmd in ("corp", "gw") and len(pos) >= 2:
        corp_cmd(c, pos[1], pos[2:], no_snap=no_snap)
    elif cmd == "settle":
        settle_cmd(c, pos[1] if len(pos) > 1 else "scan", pos[2] if len(pos) > 2 else None)
    elif cmd == "park":
        park_cmd(c, pos[1] if len(pos) > 1 else "scan")
    else:
        raise ValueError(f"Unknown or incomplete command: {' '.join(argv)}")


def batch_cmd(c, cmd_lines, stop_on_error=True, no_snap=False):
    cleaned = [ln.strip() for ln in cmd_lines if ln.strip() and not ln.strip().startswith("#")]
    if not cleaned:
        print("ERR:BATCH_EMPTY")
        return None
    did_end = False
    for idx, line in enumerate(cleaned, 1):
        print(f"BATCH_STEP|{idx}/{len(cleaned)}|{line}")
        sub_argv = shlex.split(line)
        if not sub_argv:
            continue
        is_end = sub_argv[0].lower() in ("end", "act", "act_end", "actfile", "runend", "faststep")
        if is_end:
            did_end = True
        try:
            res = _dispatch_one(c, sub_argv, force_no_snap=(not is_end))
            if res is False and stop_on_error:
                print(f"BATCH_STOPPED|step={idx}|reason=CRIT_OR_BLOCKED")
                break
        except Exception as exc:
            print(f"ERR:BATCH_EXCEPTION|step={idx}|{exc}")
            if stop_on_error:
                break
    if not did_end and not no_snap:
        return export_snapshot(c)
    return None


def load_autosave(target_turn, max_wait=75.0):
    c = Civ6Tuner()
    c.connect()
    try:
        lgm_idx = next((idx for idx, n in c.states.items() if n == "LoadGameMenu"), None)
        if lgm_idx is None:
            print("ERR:NO_LOADGAMEMENU")
            return False

        c.execute(
            lgm_idx,
            '''
g_auto_load_saves = nil
local qid = nil
local function cb(fl, id)
    if qid and id == qid then
        LuaEvents.FileListQueryResults.Remove(cb)
        UI.CloseFileListQuery(qid)
        g_auto_load_saves = fl
    end
end
LuaEvents.FileListQueryResults.Add(cb)
qid = UI.QuerySaveGameList(SaveLocations.LOCAL_STORAGE, SaveTypes.SINGLE_PLAYER, SaveLocationOptions.AUTOSAVE + SaveLocationOptions.LOAD_METADATA, SaveFileTypes.GAME_STATE, "")''',
        )
        time.sleep(1.5)
        try:
            res = c.execute(
                lgm_idx,
                f'''
local targetTurn = {int(target_turn)}
local pat = string.format("AutoSave_%04d", targetTurn)
local found = nil
if g_auto_load_saves then
    for _, f in ipairs(g_auto_load_saves) do
        if f.CurrentTurn == targetTurn or (f.Name and string.find(tostring(f.Name), pat)) then
            found = f
            break
        end
    end
end
if found then
    print("LOADING_SAVE|" .. tostring(found.Name) .. "|turn=" .. tostring(found.CurrentTurn))
    UITutorialManager:EnableOverlay(false)
    UITutorialManager:HideAll()
    Network.LeaveGame()
    Network.LoadGame(found, ServerType.SERVER_TYPE_NONE)
else
    print("ERR:SAVE_NOT_FOUND|" .. tostring(targetTurn))
end''',
                timeout=5.0,
            )
            for l in res:
                if l.strip():
                    print(l)
                if "ERR:SAVE_NOT_FOUND" in l:
                    return False
        except Exception as e:
            print("LOAD_TRIGGERED_EXC|" + str(e))
    finally:
        c.close()

    time.sleep(5.0)
    t0 = time.time()
    while time.time() - t0 < max_wait:
        c2 = Civ6Tuner()
        try:
            c2.connect()
            ls_indices = [idx for idx, n in c2.states.items() if n == "LoadScreen"]
            for ls_idx in ls_indices:
                c2.execute(
                    ls_idx,
                    'if ContextPtr and not ContextPtr:IsHidden() and Controls and Controls.ActivateButton and not Controls.ActivateButton:IsHidden() then OnActivateButtonClicked(); print("CLICKED_CONTINUE") end',
                    timeout=3.0,
                )
            if c2.gamecore_idx is not None and c2.ingame_idx is not None:
                ls_hidden = True
                for ls_idx in ls_indices:
                    h_out = c2.execute(ls_idx, 'print("LS_HIDDEN=" .. tostring(ContextPtr and ContextPtr:IsHidden()))', timeout=2.0)
                    if any("LS_HIDDEN=false" in l for l in h_out):
                        ls_hidden = False
                if ls_hidden:
                    close_popups(c2)
                    lines = get_summary(c2)
                    prefix = f"TURN={int(target_turn)}|"
                    if any(l.startswith(prefix) and "ACT=true" in l for l in lines):
                        for l in lines:
                            print(l)
                        for l in check_blockers(c2):
                            print(l)
                        return True
        except Exception:
            pass
        finally:
            c2.close()
        time.sleep(2.5)
    print("ERR:LOAD_TIMEOUT")
    return False


if __name__ == "__main__":
    pos, opts = _clean_flags(
        sys.argv[1:],
        flags_with_val={"min-val", "max-gold", "max-gpt", "cmds", "auto-next", "stop-turn"},
    )
    cmd = pos[0].lower() if pos else "summary"
    if bool(opts.get("no-heartbeat")):
        _HEARTBEAT_ENABLED = False
    if bool(opts.get("no-close-ui")) or bool(opts.get("no-close")):
        _NO_CLOSE_UI_GLOBAL = True

    if cmd == "loadauto" and len(pos) > 1:
        sys.exit(0 if load_autosave(int(pos[1])) else 1)
    if cmd == "unitstats" and len(pos) > 1:
        sys.exit(0 if unitstats_cmd(pos[1]) else 1)

    _write_heartbeat(cmd, state="running")
    c = Civ6Tuner()
    try:
        c.connect()
        if cmd == "batch":
            if opts.get("cmds"):
                raw_cmds = [x.strip() for x in str(opts["cmds"]).split(";;") if x.strip()]
            elif len(pos) > 1:
                with open(pos[1], "r", encoding="utf-8-sig") as bf:
                    raw_cmds = bf.readlines()
            else:
                raise ValueError('Usage: turn_helper.py batch <cmds.txt> | batch --cmds "cmd1 ;; cmd2 ;; end"')
            batch_cmd(c, raw_cmds, stop_on_error=(not bool(opts.get("continue"))), no_snap=bool(opts.get("no-snap")))
        else:
            _dispatch_one(c, sys.argv[1:], force_no_snap=False)
    finally:
        c.close()
        _write_heartbeat(cmd, state="idle")
