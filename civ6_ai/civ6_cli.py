import sys

try:
    from .civ6_client import Civ6Tuner
except ImportError:
    from civ6_client import Civ6Tuner

STATE_LUA = r'''
local pID = Game.GetLocalPlayer()
local p = Players[pID]
local cfg = PlayerConfigurations[pID]
print("PLAYER|" .. tostring(pID) .. "|" .. tostring(cfg:GetCivilizationTypeName()) .. "|" .. tostring(cfg:GetLeaderTypeName()) .. "|Turn=" .. tostring(Game.GetCurrentGameTurn()))
local t = p:GetTreasury()
local tech = p:GetTechs()
local cul = p:GetCulture()
local rel = p:GetReligion()
local resMgr = p:GetResources()
local curTechIdx = tech:GetResearchingTech()
local curTechName = curTechIdx >= 0 and GameInfo.Technologies[curTechIdx].TechnologyType or "NONE"
local curCivIdx = cul:GetProgressingCivic()
local curCivName = curCivIdx >= 0 and GameInfo.Civics[curCivIdx].CivicType or "NONE"
local techT = (curTechIdx >= 0 and tech.GetTurnsLeft) and tech:GetTurnsLeft() or -1
local civT = (curCivIdx >= 0 and cul.GetTurnsLeft) and cul:GetTurnsLeft() or -1
print(string.format("YIELDS|Gold=%.1f(+%.1f)|Sci=%.1f|Cul=%.1f|Faith=%.1f(+%.1f)|Tech=%s(%dT)|Civic=%s(%dT)",
    t:GetGoldBalance(), t:GetGoldYield() - t:GetTotalMaintenance(),
    tech:GetScienceYield(), cul:GetCultureYield(),
    rel:GetFaithBalance(), rel:GetFaithYield(),
    curTechName, techT, curCivName, civT))

-- Diplomacy / Met players
local dip = p:GetDiplomacy()
if dip then
    for i = 0, 62 do
        if i ~= pID and Players[i] and Players[i]:IsAlive() and dip:HasMet(i) then
            local oCfg = PlayerConfigurations[i]
            print(string.format("MET|id=%d|civ=%s|leader=%s|major=%s|war=%s",
                i, tostring(oCfg:GetCivilizationTypeName()), tostring(oCfg:GetLeaderTypeName()),
                tostring(Players[i]:IsMajor()), tostring(dip:IsAtWarWith(i))))
        end
    end
end

-- Units
for i, u in p:GetUnits():Members() do
    if u:GetX() >= 0 and u:GetY() >= 0 then
        local uInfo = GameInfo.Units[u:GetType()]
        print(string.format("UNIT|id=%d|type=%s|pos=(%d,%d)|moves=%.1f/%.1f|hp=%d/%d|charges=%d",
            u:GetID(), uInfo.UnitType, u:GetX(), u:GetY(),
            u:GetMovesRemaining(), u:GetMaxMoves(),
            u:GetMaxDamage() - u:GetDamage(), u:GetMaxDamage(),
            u:GetBuildCharges()))
    end
end

-- Cities
for i, c in p:GetCities():Members() do
    local bq = c:GetBuildQueue()
    local cur = bq:CurrentlyBuilding()
    local g = c:GetGrowth()
    local growT = (g and g.GetTurnsUntilGrowth) and g:GetTurnsUntilGrowth() or -1
    local housing = (g and g.GetHousing) and g:GetHousing() or -1
    local tl = -1
    pcall(function() tl = bq:GetTurnsLeft() end)
    print(string.format("CITY|id=%d|name=%s|pos=(%d,%d)|pop=%d|housing=%.1f|growT=%d|prod=%s|turnsLeft=%d",
        c:GetID(), Locale.Lookup(c:GetName()), c:GetX(), c:GetY(),
        c:GetPopulation(), housing, growT,
        tostring(cur), tl))
end

-- Visible plots around units/cities (radius 4)
local vis = PlayersVisibility[pID]
local seen = {}
local anchors = {}
for i, u in p:GetUnits():Members() do
    table.insert(anchors, {u:GetX(), u:GetY()})
end
for i, c in p:GetCities():Members() do
    table.insert(anchors, {c:GetX(), c:GetY()})
end

local mapW, mapH = Map.GetGridSize()
for _, a in ipairs(anchors) do
    for dx = -4, 4 do
        for dy = -4, 4 do
            local x = (a[1] + dx) % mapW
            local y = a[2] + dy
            if y >= 0 and y < mapH then
                local plot = Map.GetPlot(x, y)
                if plot then
                    local idx = plot:GetIndex()
                    if not seen[idx] and vis:IsRevealed(x, y) then
                        seen[idx] = true
                        local dist = Map.GetPlotDistance(a[1], a[2], x, y)
                        if dist <= 4 then
                            local terr = GameInfo.Terrains[plot:GetTerrainType()]
                            local feat = plot:GetFeatureType() >= 0 and GameInfo.Features[plot:GetFeatureType()].FeatureType or "-"
                            local resType = plot:GetResourceType()
                            local res = "-"
                            if resType >= 0 then
                                local rInfo = GameInfo.Resources[resType]
                                local pt = rInfo.PrereqTech
                                if not pt or (GameInfo.Technologies[pt] and tech:HasTech(GameInfo.Technologies[pt].Index)) then
                                    res = rInfo.ResourceType
                                end
                            end
                            local imp = plot:GetImprovementType() >= 0 and GameInfo.Improvements[plot:GetImprovementType()].ImprovementType or "-"
                            local food = plot:GetYield(0)
                            local prod = plot:GetYield(1)
                            local gold = plot:GetYield(2)
                            local sci = plot:GetYield(3)
                            local culY = plot:GetYield(4)
                            local fai = plot:GetYield(5)
                            local fw = plot:IsFreshWater() and "FW" or (plot:IsCoastalLand() and "COAST" or "DRY")
                            local riv = plot:IsRiver() and "RIV" or ""
                            local hill = plot:IsHills() and "HILL" or ""
                            local mtn = plot:IsMountain() and "MTN" or ""
                            local own = plot:GetOwner()
                            local unitsHere = ""
                            if vis:IsVisible(x, y) then
                                for _, pu in ipairs(Units.GetUnitsInPlot(plot)) do
                                    local puInfo = GameInfo.Units[pu:GetType()]
                                    unitsHere = unitsHere .. string.format("[P%d:%s:hp=%d]", pu:GetOwner(), puInfo.UnitType, pu:GetMaxDamage() - pu:GetDamage())
                                end
                            end
                            print(string.format("PLOT|(%d,%d)|%s|%s|%s|imp=%s|Y=%dF/%dP/%dG/%dS/%dC/%dFa|%s|%s|%s|own=%d|%s",
                                x, y, terr.TerrainType, feat, res, imp,
                                food, prod, gold, sci, culY, fai,
                                fw, riv, hill .. mtn, own, unitsHere))
                        end
                    end
                end
            end
        end
    end
end
'''

def main():
    c = Civ6Tuner()
    try:
        c.connect()
        if len(sys.argv) == 1 or sys.argv[1] == "state":
            for line in c.read_game(STATE_LUA, timeout=8.0):
                print(line)
        elif sys.argv[1] == "read":
            for line in c.read_game(sys.argv[2], timeout=8.0):
                print(line)
        elif sys.argv[1] == "write":
            for line in c.write_game(sys.argv[2], timeout=8.0):
                print(line)
    finally:
        c.close()

if __name__ == "__main__":
    main()
